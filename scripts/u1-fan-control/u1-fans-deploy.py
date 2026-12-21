#!/usr/bin/env python3
"""Install or roll back the U1 auxiliary fan and top-cover fan patches."""

import base64
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, build_opener
from zipfile import BadZipFile, ZipFile


EXTRAS = Path('/home/lava/klipper/klippy/extras')
SERVICE = Path('/etc/init.d/S60klipper')
PIDFILE = Path('/var/run/klipper.pid')
VERSION = Path('/etc/VERSION')
FULL_VERSION = Path('/etc/FULLVERSION')
SUPPORTED_BUILD = '2.2.0.262_20261207151246'
OVERLAY_FLAG = Path('/oem/.debug')
BACKUP_DIR = Path('/userdata/u1-purifier-override')
TOP_BACKUP_NAME = 'stock-purifier-2.2.0.262.py'
AUX_MODULE = 'fan_generic.py'
TOP_MODULE = 'purifier.py'
MODULE_SHA256 = {'fan_generic.py': {'patched': 'cc493a20675e99a2c066c685829e6780f46a69327d2f19bb4f3eb3916a5e0bb6',
                    'stock': 'ec97458d78b45288b7281e9487ef0ef8beea35a10238c4d0d846b1a0280d8763'},
 'purifier.py': {'patched': '4da0d01f9fd7836edc40d47ce15367750d10c72a450738d11d97c0b9056d48df',
                 'stock': '91c9743e61296ffed733df7c0c91710de055e574ca60370273bdf60b12928024'}}
IDLE_STATES = {'standby', 'complete', 'cancelled', 'error'}
OPENER = build_opener(ProxyHandler({}))


class DeployError(Exception):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check_build():
    version = VERSION.read_text().strip()
    build = FULL_VERSION.read_text().strip()
    print(f'机身固件构建 {build}（V{version}）', flush=True)
    if version != '2.2.0' or build != SUPPORTED_BUILD:
        raise DeployError(f'此安装包适用于原厂 U1 固件 {SUPPORTED_BUILD}。')
    if not os.access(SERVICE, os.X_OK):
        raise DeployError(f'无法执行原厂 Klipper 服务脚本 {SERVICE}。')


def inspect_modules(names, report=False):
    modules = {}
    for name in names:
        target = EXTRAS / name
        if (target.is_symlink() or target.with_suffix('.so').exists()
                or any(EXTRAS.glob(f'{target.stem}.*.so'))):
            raise DeployError(f'{name} 的模块加载路径需要单独核对。')
        data = target.read_bytes()
        checksum = digest(data)
        known_hashes = MODULE_SHA256[name]
        if checksum not in known_hashes.values():
            raise DeployError(f'{name} 的 SHA-256 不匹配（{checksum}）。')
        if report:
            label = '补丁已安装' if checksum == known_hashes['patched'] else '原厂'
            print(f'{name}  {label}', flush=True)
        modules[name] = data
    return modules


def api(path):
    with OPENER.open('http://127.0.0.1:7125' + path, timeout=3) as response:
        return json.load(response)['result']


def klipper_state():
    return str(api('/server/info')['klippy_state']).lower()


def ensure_idle(rollback=False):
    state = klipper_state()
    if rollback and (state in {'error', 'shutdown'}
                     or state == 'disconnected' and not klipper_process_exists()):
        return
    if state != 'ready':
        raise DeployError(f'Klipper 当前状态为 {state}，请等机器就绪。')
    result = api('/printer/objects/query?print_stats=state&virtual_sdcard=is_active')
    status = result['status']
    job = str(status['print_stats']['state']).lower()
    if job not in IDLE_STATES or status['virtual_sdcard']['is_active']:
        raise DeployError(f'当前打印状态为 {job}，请等任务结束后再执行。')


def read_pid():
    try:
        return int(PIDFILE.read_text().strip())
    except (OSError, ValueError):
        return None


def klipper_process_exists():
    pid = read_pid()
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_for_ready(old_pid):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        pid = read_pid()
        try:
            if pid and pid != old_pid and klipper_state() == 'ready':
                return
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(2)
    raise DeployError('未确认新 Klipper 进程就绪，请检查日志或执行回滚。')


def stage_file(destination, data, mode, owner=None):
    with tempfile.NamedTemporaryFile(prefix='.u1-fan-', dir=destination.parent,
                                     delete=False) as file:
        staged = Path(file.name)
        try:
            if owner is not None:
                os.fchown(file.fileno(), *owner)
            os.fchmod(file.fileno(), mode)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
    return staged


def payloads(variant, names):
    encoded = b''.join(PAYLOAD.split())
    with ZipFile(io.BytesIO(base64.b85decode(encoded))) as bundle:
        modules = {}
        for name in names:
            data = bundle.read(f'{variant}/{name}')
            if digest(data) != MODULE_SHA256[name][variant]:
                raise DeployError(f'安装包中的 {name} 校验失败。')
            compile(data, str(EXTRAS / name), 'exec')
            modules[name] = data
    return modules


def save_top_backup(data):
    backup = BACKUP_DIR / TOP_BACKUP_NAME
    if backup.is_symlink():
        raise DeployError(f'顶盖备份路径需要单独核对：{backup}')
    if backup.exists():
        if digest(backup.read_bytes()) != MODULE_SHA256[TOP_MODULE]['stock']:
            raise DeployError(f'顶盖原厂备份校验失败：{backup}')
        return
    staged = stage_file(backup, data, 0o600)
    try:
        os.replace(staged, backup)
    finally:
        staged.unlink(missing_ok=True)


def service(action):
    subprocess.run([str(SERVICE), action], check=True, timeout=120)


def replace_and_restart(current, pending, rollback):
    new_files, original_files = {}, {}
    try:
        for name, data in pending.items():
            target = EXTRAS / name
            attrs = target.stat()
            mode = stat.S_IMODE(attrs.st_mode)
            owner = (attrs.st_uid, attrs.st_gid)
            new_files[name] = stage_file(target, data, mode, owner)
            original_files[name] = stage_file(target, current[name], mode, owner)

        if inspect_modules(current) != current:
            raise DeployError('模块在准备过程中发生变化，请重新执行 check。')
        ensure_idle(rollback)
        if not rollback:
            if TOP_MODULE in pending:
                save_top_backup(current[TOP_MODULE])
            if not OVERLAY_FLAG.is_file():
                OVERLAY_FLAG.touch(exist_ok=True)

        old_pid = read_pid()
        service('stop')
        written = []
        try:
            time.sleep(1)
            for name, staged in new_files.items():
                os.replace(staged, EXTRAS / name)
                written.append(name)
        except BaseException:
            for name in reversed(written):
                os.replace(original_files[name], EXTRAS / name)
            raise
        finally:
            service('start')
    finally:
        for staged in (*new_files.values(), *original_files.values()):
            staged.unlink(missing_ok=True)

    if inspect_modules(pending) != pending:
        raise DeployError('重启后模块校验失败，请检查机器状态。')
    wait_for_ready(old_pid)


def run(action):
    if os.geteuid() != 0:
        raise DeployError('请从打印机的官方 Root/SSH 入口执行。')
    check_build()
    names = (AUX_MODULE,) if action == 'rollback-aux' else (AUX_MODULE, TOP_MODULE)
    rollback = action in {'rollback-aux', 'rollback-all'}

    if action == 'check':
        current = inspect_modules(names, report=True)
        if current == payloads('patched', names):
            print(f'两项补丁已安装。Klipper 当前状态：{klipper_state()}')
        else:
            ensure_idle()
            print('检查通过，可以安装。')
        return

    desired = payloads('stock' if rollback else 'patched', names)
    BACKUP_DIR.mkdir(mode=0o700, exist_ok=True)
    # Share the lock with the original top-cover installer.
    with (BACKUP_DIR / 'deploy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = inspect_modules(names, report=True)
        pending = {name: desired[name] for name in names
                   if current[name] != desired[name]}
        if not pending:
            if klipper_state() != 'ready':
                raise DeployError('目标文件已在位，请检查当前 Klipper 状态。')
            print('目标文件已在位，Klipper 已就绪。')
            return
        ensure_idle(rollback)
        replace_and_restart(current, pending, rollback)
    print('回滚成功，Klipper 已就绪。' if rollback else
          '安装成功，Klipper 已就绪。', flush=True)


PAYLOAD = b'''
P)h>@6aWAK2mm2Yi(PR|r4qFQ006fJ000yK0047zZ)0mOW?^n$XJu|>a%p2OaCwbXQBT`25Pr|EIE9BKQVE4gd#EVd#0n3a7
*g5OG+AkKNjwrevmKy9{CCby+9s4$_@SxK_kH*I?tDkEY@0?Z19>7em@+YtD1=lBqhwWK2CFp`sm#zj@{ZtAHfzO;(m;3_!P
)fm^YPjAYzpulAGm;@!KD;JDmcHl`!Dx0b^BPLxo`w`CD)Mi3ZYKcutLbVHj1xWL!nxcp&}6o234&==5BL+^9!zTe>{AGil-
<v#$K*u4KeU~quuNOR<bC#C_FE%60PA@aY0;HiMU3Ail;LVXr*<=mWw-f_4S4=Zx@Siti-
B;IrvL7+6C1Ok|I)&SbE>VGR%Q7F1TSV)L7*co2Z-
@QAcZ+HOEaCmI%A^xIn{tV;GHniJkoDHzt)~=RdKblD0BTm#xX<qhL<Yd>ZegnMi6Jhq9J1igi<Q6Gp#}PycvZm@6i^4~52+
l=p4J<mxY`CiI<;AB{1w!h(v0iq-8COJ!XrA`AUd9{maUwDBif=z%r5z{e4L#rqI6L!Hjw$GhV1F8f#>&Q9=%tCB1_7-
GiRL6J3*z@gv2q?4lSKW3Y00s(!3$(syxTUJt9D`Y*84S><E3;*xbHztW>3jejJ&7eDtTF*w=>e_rhbax$OwFgU*IE_aBJnt
bFa5|mN_A<ZWqr>-
c=WqZu#%!_^YZByKn0@!#*6UCwHdg#b=I}b2iV;2s+9U>p83ejbQ`9<m*+K9r#m2zGeYg~mXuz?|ez3%-lvH6(1>|-
*8c8zU1e(D!O|lT9m*C@C92;dhs7X;$SX)oBtF<kM1+=;^Ek2+yhSxYKtU}W&u}j$iv~%B5?mdB?xuApLEbGf+&5kjzWMccm
LTqomGmQ=wEAl)Wo>(&0jVqdpnDeJ_G)Mc(><#aYm-h-
#O9KQH0000803l9`U0i56$u}eb0OaWa01*HH0CRM2V{0#Pb#iHDX=QRQaCz-
L+j1MXlJEKon650Tm|`gBc=wdbOqEumW9_jel_V!8<+xZQawtvA+s=?yv?{&s2ke*ZH|(eEmuxpKGq^M`GbEkFdom9;HG^(6
8jbD-&}byn#XMcI$^7OfnccM6JZrP%Z5l@-
_;Y8R&Zn%y5>aTenq=`{IA6_{ak{hf>hN@Md3AWzA6&h=I31jwvht_Lx(?i{S5@HlEx41@?<;`z*z=v8r|j)~6thu0PG-
q6na{GFw`a%w!O8KPeg&E}+SyZfGMdC}ium@}JWYUW(S(gxvmqjmCdu+%AU`@gdowtCefaiY`xljv?*sCq`Fz5Lx6$-
EPE{rGueZ@ETe5L9W6#(!o-
X1vTCP%T&@$%L!u!$vESe@mUTQd>Ez|i#&~bjzf89U4s!9ql4Cpvd<J&k|DiV^}4CoOA;J+8=Z{ZX05*RSMv8cL>fX5&^y!O
{;m1`EYe+#w0o-b`CgelnBIqttYeD~&RaDMh<|6*`_HMl%{d;SI_<>almi=jU|-
M@N4kIvqmUU@<P;=*0@&(AKdN~`?#Mc0MBdVSHqe0}!jIK-
Q7=dXV)n)>6}#ou^kgLmi0I4Vv~ulg519KNCXT2$Kq`|HDZmsbNEPsjZ?hd%{K2C@8W0eNzI3glLSQ;<97{fm>c<C7yka^GE
oF!Yc979v%Ec7&RMZXSrLD=>&dKJV@v{_y?as{i&}cI0IcqNoy^d3kctKOP)ioLrq89lja7JvkMaj!%4=M$mfv)9K+`Xe81s
`t;=V=%W9&@0B3YpZf&lalZ;=_XPoZc>HhJu|Yw20kAt#Ibl~|AD+Dn0x8hve-V(VdJm7TPJTGNIyvJC{Ic(-
Rw#W1R}c#Vad8#o6A-
&osITh83ei)L*ojc|<als#a@pto8RqQHjwpWq?&9Rti4^#&pU(U6`F&HW<7S&Rxl(F=03lZ;kIqhCoj@Z`-
eBS8VwEQ2Bu+cOWb;|G81-
gxDEY91wJY3%Q9Oz62g_s{HxF2N*tP{ECxwQi2CV^gH%~t*AZUJj=TX>pF8w&dkt@%;z?b19$})B?TlFfMT}8v&`4r4hdcZM
)iDiQUTG_#%mBo{Bn=L>=!*}?R%;28|{K}%~ViNNz;mv$9;Xii;3VaZ<GZ?4wzpvuiFa`n)*Q4`Fez`vqFIr|L9{d)1AO#UG
z>`s=-^9y7wgfYlN#f&A@ob5}z0>(jr!ZYi0T^HAuadDtcapIg*fK0ufEM6Z@eWq6{<?4NGWIp7?GF2<Ah@VM23tF04^6-X-
3I?Y65ZqL6oVH2fXgsWZio+HYzN3x_scZ;b+DM<#c6N9Lwx?23_l_>(<SGA50o8IYCawhuH(u44!%=l-
4A6)!uRfemnd=@rK7tjjR%XnY4248VnP(kZdc3E{BAbL7I8eH>so>=V^euod%rKz-gDnaP3~x(2oy>nu}R(i7eqOGC`j=Jkr
DmGB}Kk$S#k}o`w+Y$C0?==hmfBD!UO@a0l|Zg{uE7CF(2-
p0!X&_ZWhR80Y2ux%_5dOKtbz`Sv(gED472)YJJKsVFWA~bUK?~{{n7s{%HYynAy#r%;z6hi-
9QGYGRS5#klEkg>B?I0X}y!tN;Z9ir-B^-^-yugURC9_|XbHVeraZ-
A=G<A>6IvXWJ0yAiQ85?=z^Xjf@xn1IcEuw5<WKySwYMa+&LLv(n-{q4Ct9@vAx)2WdZAdUv&Ryu{$}JZgBhow3-
q#@()|@PVnka$UO%?P~B`71f|KG#AKE-PFk{dADdNfmdR5y|m=p<Q6dk)vHkViZWkYgHiA0y#8K~8uXTV;_cVQ_<aU5JT-
20HPeAf*n9~Sv7xSqwBpZtO!p;<QJV8gVayrai8FW~E#uLkDAm%C?$TJ0L4>+`W)PtF(yq>(mS9gb8<`zds5bmWsWO9gSg3^
~fzqs?mc@@f^7D7B^I~_`?24!CVm0GaUYL%LSCa|j6351X3w{l8B#pePl=p_EIZ&^(bWyd0#sJnB{HzyleQ7;nNQ5m*QNF}P
@&7H)Egy=Wp==_tw18@VP#5H;t%A#_8*yG>FiM8Y+}T%8lamcT96@5C{T>}RQ&Xva-CNY#SuI8|q*@kiN29-
>T+<t>`2{B1&-8l!!dF?-ms!_}*K>aa3D7JOAe%*tY4j1MNJY6;V-
crW0=j6nY*=;6Qj2JLi(X6C!C#$U=Af_(1Z_sm7HLe$Y&>^)5RF{Q#>qtXtwuz3<4HfB`D#JyQ#QPfhaV*y9TC-
9@!pwhegFmAC0vCPATdLCpcHq6lyA%*o07Jl7aB9v^c}{pHP_U>5KdGv5L)>X0LV7DoP5^lAK%g=HO3N&!hq79^#X1Tf~5iH
g#ZQ2Wmt4Q|AaFZ?q-
5=f(ed^)%EYaxUHg415OUnu|dRL3$Z>E@S@BMaby}UFTI7!9l~3b;)rnynzO>hr@QS2#_Rcf5=XNFr(P1U@;R%C%k<Vm^qD1
*#wu;ky>?n~)Mrw9l%H+D!r-
&P7brQ;b87YpESirVYNK7&l1Pd?<?5HB<t4f503t;f<CNTkoEps9Y^LR1MF~9q1(v{5xc;@ktbtb#I3Hs5z_h7tEjWFY)Ppp
~L_OI0^UeZlQL{IkdFmQ<T60=_o)(*BmK74#wA==XavNBn0znPSBY-}K-
4U3#Xmtd_ZQC4yb(<DPVBChi5tz1WZ3N0SZH*4RxuwytZO_i=B(7m)^uhY4jR`-0+L$2J=ddwCjmNX-dJ^NVn`LVF=YjYv$G
%~4i0`^?us=K60W6k-
BD@4mk>o7&kCK~Y8BGTB6>jj_5Y#ZW%lP&I9M*~89g88Oc<JSa{N}Jir=x(k?YsHC5~~Vi4xggYFz1gf=4Xy9AmIU23S=u3w
4=?qskodvwGE@m<T@IDbnDY1cH}as0pRB`M#yEi^9gAyiDFHnIeA2jRZRgtim&IZ*)aB0#|>eqG}QVnWfpza@a=UTt>I}m2r
PFGxC`NBj#{GKCzf!H1^ceGi>S}6_@X2ha-
#)(UTt*{H_jqo|5N)KX?%l=e5v@_^1=;<*S470u^82GJ5U7Xd?9QgW8Z4v_rMahEaEhoj}jOMxVTrNiX2d`7IS!evspHjO9L
(~59ayeKi65hqLgkA4+6BLSAH7s_`n{^<2lV@qc}^_cr=jFgaeFIbOn5vCd&i{eMzzSS7`7Iis9!$7SFP|vnA>&W3IBeMJW4
5qVi9~R$!%P5$EH$p~Yh=$Oj7FW5d;>o+h}9&~h1GI-
~^!_F6WVBIW&33ezkBya)#kQhqb933Wian1U`?O?*0<D@{*9oE*_Xhh8meVv_Mml;~)R4LwGKI;*gz(1@bi_|T(n7a-
<|2nJ3;hoGMR6r~BeC7Fpn`g9|^mRsS>Wsh9~_+rOYdKn_)kU9CnBqXz88c$<xS)8s96i1us534MMpj%48D6U08UYw*L56=u
xptO$CE5Iwk&`~lTlSBj|nwxIq;8sp3v{jqM+ie-n=aXc1GXS-peB$mbu6uxUMGj<NVc?`UaI`|@Mc;^tWl*F_fiz;g(Wn8U
79uuYvyL!Z2<o>m1nRqBkZVDUhY}PP_@0agX_CdldWGm9%4<Xr@v>eD^uZ%f9k}X*D1=KZ1=3>Wi0J<sd=3<seO{Ntu5yS*z
n~%ykx>dn>J=+?+e;GH3i5mo>hAX+Z1oN%;YReTG7grLVh9f&*O2p9k85v=uW;OigXG6*_JZ!;`8qg^*DfeITBUp`5#IjtLd
3rg;{{i5(`W|FcHF=KFGjKO6*LK|pjJwUox-co5k)LH;@*G!Ydl=>mUw-aPlIekwhvK@wxlth5A(@SZq%gchRTZhA<iE%XF?
#HqfE^qqwJ%aF2OVc><lV>vGqZsE`e0XtVmdW?uyX<>4)Z?-
3*;+3x5@kYH9E?c4!HIS<JeI^C?K)sMQ4fnTI4a<r>CtIvVKjE28?|gX;VGsPx(g$QvJN{9{F=KOUasXUVu#(vdnJjTN`M`1
%%@%%Vk-zrDLHi7t{rdW6y4Z9!K&8!hH&-
x_jweWQe;q1KXaf$mA1k5Kj9o)N413)C2hC85(+<KrY*Ebb3b=il47`Af$wsDw`~VcRIx`<hsJw;k})3mIwz?sRPl_X0*Hwl
!N#;{*Ojju>9@_%We8`3le`$cNEv7*CuY<Zq<{_+@Udn3UAe)Rfvmwwy1THdo-
?mXHI_UF_)nYUnwB9<QehksbF~&q%0sAsK%~t_o?(No^DA^z6soatj+8tWJ4)nOxek5T;K_x?F*=%0|N|9nok^D-{e;EK1U-
0*v#l*jc>O0<hULwoi1g8gyl6nzlpFY5xbuP6UuT%buH|BUWfPLs&(63yhrYgi0a@*YD+ly8>cr2$ERYs$!f8KMp-
7(LyS)JK!<7tGE<hx?WtDEC;Qv%{NC}R+g&Zb9m1cS0n!rv#!rLtE@Gld&(}b_n54Mr!U~)?sezOToR1^Mxk%fy2=v}{HJ{~
Na`79`>ZIO7cJX~!(%Kox|jYfOzXgjTgO$Zkq|?DWdMRGohrM`lb%fve{UjIVdUPO%9lNFfxLAl%Az-YIG^FZWj!)_>yzQ~&
U#amdVQ#C^y8LMkktluq05R5i(;ybtGO+0L5c(|wl8V`N)@U$;Lskl0>#U>|MW*Dx9MOce{0-
$ub@8^JB&czB$>reo;;C(8RCG^0c)^l<%{p*#sfL*9z`x4Apy)OlYe_`xNUU@TAk+1{vfS!TTw2+g*Nr?SqBbV&2Y~wi$2AU
dR(UWCN0w6lS0&`$GsC^@PvvmaJwqk8`@;SyL}q~>WEqqE}60SVoCx1j~OWV+;!CaKqJ!;R$Did9P^`dxwh{u>z81gxUjQ`t
)@~LwV9n_D8L7r_~*g$<qdE#((DLh$~*n@G`nh(%bQ!)R6mB#*u*N$3pXv)EE>{=FbWJ;X&PIHn?uK?C4UT@&=9{y@rKZVdh
x54Flf&pyI#*44gM}%k-rz@3?g{?@0m%aI!EoR%v+akBMkR;ZH844nkwB_Y90PTd2Q|l;iI3+rq{ws6Qvah$C$-
$a_`JPa@xt>%#ZnR`SdB(L;e$}VJ9(8(|Ov`okZRhxu-aefVR=k>Cdx<zM{cbu(Z%-
C&PuA+CujQ&4_GQnEjO5G3A`W@vlj?d}2Asc7h5gzRH*hSpik%H$}XDs?R$Rsd^mnPLYgY*R7{G*Ws<jrPl&AYS622>HCg#G
3|tn@;mbEH5tu5kU{ZAE{FY67r#2Lu9Z^7X@nF$k-
El^yL<%N6KS5SgKlX+{?wqTEO$QXsU!7ze$UDkZ*3jiXo_Ume#aILDTe#h(fdkK+ozhi<TbtI2cf$AbY<&SrA2%DM6(*j1+#
yP^f!(M*<vmnJ&Q|)Y&b4GMW!PoaSR`j6amk8ng;6tfNNB|mAhvJe2HOdMs*m9#!`x3fSNIkM;#?o<j>ujimAABw*>`Le!^o
*>ZR6E5}$IZLhWy?T1>~`_f{+gHD9b+F~iIP<5bB2Aq4bhNBz0|XIfhEEMFoG=urObo4t6JFV|SQESnQ*!WtNqo6Wkn6cd5*
Eyd)DK1LSGA4YA<h=F5=2d^3BNX@3X0@ui<PN-EO+BUN_Nv1<Os}M|{M+;Ew><@74{uroM@H+<MuzzCRU;pKmcns7yNL3IQ1
`$0tqL=S!9hmW436EjWHp<+E1m^+*3x(XLFGXSL4hu`MD_@F8Q#Tfp+j$7VquU(=H43#OZtx<~($^V4lE-Mebe8k8c&^@bR%
K;*S2L&pJfd0=2*Ua*9)$7|s30M;^4ytIXiO(k%C^kRClj%8$FJe0@5_k<sT3<q#*sUH%<yPPJ|07HF+RdM$FgX-OyxLhV#r
-{w@9AJL+~`6YkukE3N@70FfYBB45G<oe#h77!2ExrLLxjC32bsh8KeeLfpgR~%I;@cbjJjQb`-
J2QcARpTV8>h8>Y!(*=n30zPs!<cJ+LD;gW8wk~7!?>Z@p~8>v!V1Pc<Bj417$M-
~NW5Rpfr0F^aX!SpnU_9B>_y3#<QFQJ*}#8KQljZLTP0*V~%6d2}QcNB%W<c316kl4bWBk$RBMx8};ESCy-
@tj}{yK<iJuys(9eeGS{$HzZ6J;~>$;si?`qQaznsA#L})skQQ0<XIE>{UI1hCZveWf@|bHhYvB)?|h=j%_m+7(!3k;c7XDs
ToH7P3{>-55ADGPzYU`ESnhvB{IV+c)-
1un>FTP`LgBhLi_qwurb_$S}XRtqkdf=>hY@;Vifa%WuQTV^Ys`vh?1a`jI?xQb(-
D4>&BYG=+>IY?MHaVGFzsrA^Iw#0V@B2X4Jdg?(@Cwi*LW(gI`_#Pos_G5IIg1(kz~h#6f^oLq7l@eWM~06_r+_+VNqapjtu
d7KZhUK|`w*d`{+k(cG14YiQ-
x(Jo0uoq8wZWq>``6)QRTXH=nrRWb9vcD@tH;b+mAJV%ZbbcqPVNCET6ZedF}ztm|_OFg)q<As!#uMUJdu1F;6*o9`e`Z{Od
cV)~bc1FuwSgx{t6O0-
YM<qh_a(LjAZ@B{iUR;o(DwcuKUX&eG$ma;<Z8uI2ccR4t6iG|3b9cu9yt_>%F`LBl+5rQ_uIdImXGFlJnlvot3&Uz?Ec8~{
t6e93Dmq(D$qK&lRqdVPu?Q?f)y4Q%e9xUN=Q8FezwFMq+z&+VfPIzWSu~hU#k-
n>F4N@ZhKCo(d<&B(o!Zkiy;oV!&jux{WvT!@CDwR1`#8fxgXXNzdq}}Bv%<u-
8b?HPp{C`0&Tf;N+b8VjnQ2fPN7A>^Adok0b|fpdzI2|C8@uc))-s2aNvol2EFv349}V?887%@DPzL~*%-
F#4@7tFDvs(R17QccSr!ID~o=R5!xxG_hT6f2(c9yZiljBw;mFyU>wd`cj>9!2h`avc5NE4v|9c13B^klrA9q9Z{3}?3MHQL
35g8b@ilS+KKM^9@KTC+cesUwt*Cdq%qV1uLKN1O`fX^$AF<#Ce2j0t8*!HF?>ASxJ4nfI~hER|1as*+L7+w@UV=5huSr348
KAFQfIX4&B^huG3|Dz&;+Kf<<N51WVJydCY4*uA|yu>Ui;4XtwKz*|rG!|Z-KjltmKN-
v;}Z|+gSMUxfJ@f9r@$rImzVeF7k6x1*~VA13*y3e$$g}jg#Ne1KV06d#y7Dp+2FGqMg$M%8!?|=RmdoPVHPwVrc&0c&3laO
pa;oBo#?60E9grn!_w<7R0uJ74?_bZ+V2iuviNO@4a%V5ZdIt#B%8Ueu~OImSxGT8X&(>(Fv-QUY%=qFrt0DFD_RZJIAigjs
D2_g~dZ^^J?CMw2sQ<X=Q5(d<u&NL@DZ2lNS4j)V{W!SJl<~u(Uusf7Jb8i;3p9v=xPZZ?@P-
e&rzk&&o1y8z*^ytPX<V}AULK!}J@pR2`s~*cs$T{o<5^*&CiGG=CENjk{hAowfMd}rP>3lx8=16Q6B~sviHJQUu$Lq^;Y0M
DKY{eH;xsb#va0~PSFgDGCIQj96LNs3XbV(~eBIM(KnY8HQ%%@)%edCO%cF|6HO<X<UKCRoRATERSy+T@oiTTRwB$yd?cxg6
NIo3r~^*Ol@y{$>u`XW_ALY0>DtmS!l14Znf-o3b7($YtV`E`w!gqaLRN>KPUYZW7DuN*K;ibY0>#J7x>-
|*nGU8vUxLaWlIWM-gh7yacYs${foRRfPVbH3D5StV4`F4SR$yf@bxz@k%8P;xwNqMALQ7nEm)-
EG_35&Ba;%u01w$iFaw3FvBvZhuR?{U!8fkmu2LW-
5a{w<cT*N6ip!jB$FuwAuQy@gX1ExWu9F1k3AS(PzSCPjr~@|2AusBgd}qiPF+dmVYTXlmFRZUzMVwG_RrY$~)L6lx@EsUll
98<QujJflY3`VZ_dbS@jlI4;E?s$$+F5pMulP8kQt%Le^UQ3M`4_>-
c;t0|!Ym^sb6jnVHm^VpZQ9cFA{APx1(i0~wKriP!F;bi|f0o!P{C=AB=zE1$Asqt*k)cRbaWFu$1>^vEja$&Nswlw$nc3yk
XFK99Ec;mWyQa}`dU&aEy064ll?E>>}QtJZ$cwp+P}D?<_djV^N+uo<&G6f`MYS%Mp$c|$mB%4BPcZ2fHP2(!ZUS;g&q#e#?
-<G;&Nc}Xl;m9%T6K!Fr&HJTZQtCT-&lgOI-VG$KKscG(4+zI#D8e<bVH<#p{F_y>dUYbBew2)N341~p$otP;PE!Q7APKx5X
FIS&-9%$`|DTDT{Mo!hJNgt1TKdj3&sxN&t?wOy7%Nc4ht#(sBbI6+H$VT$<+mKizv@Dcir+oO)cA`>jTHxqSFr-
+Q1Pn=Gy*$kup$QLQ*7w-
hG&1OEy+jt&;Q)@gt6{7iD?vv<J9v2!m3cl}%x9y4n_e%#d>F+tM(Kb(*vx+XpZ`A6=i^T);lXFz_<1G*ka3InlCO-
g2aAi3ZPu6bf4!8$na9di9?Pgv^sZE5Kg#lmcAU#ZsXv05SEVV_U%mb}xM6z4r%O5s9=!&5uf$NK3+m%kPeu3-
9t!_weESy|-(KzL0u?N$f8RV5{>yUM4e(He`JbNjm*q*5epykY)tLWpp7bC1T*{{2b0y!GND+;2>tCx-
F<t)W%v8V4`)TRR_<Wz#g<&pBwtXwXAL6=!buM|^?wzevdOIsax|qT7msEa5B5hfDDr!OAdRam6A)E&e&t5V+vr^C(R;AX@$
%Yqpo>^%$IP6Aw@XVZ{g7+IRkUM8ae|z)cm-Kdp975~#HJwgn&7KaVc3C$));hghmWpgEeXJN~_OO<Oz`y=t%l0a>HO>ZUNE
JTM)YY3H!R&|tN%b<8n&gyaYbdm+NYR6LSUcHpnr7C$rb;1WzHWP9#N`D5B;rLZP<cPf*X-
NQx0u${!h&9gs?SIiW0j)}xq>T?TxgOOUcr+e3j~jA^_a$QIigw*&7vENM9>D`!YQMXe~-
>lA)YP+6BO7&Lb!opq7c!6gXTT2;KO4e6RwcSdc4pOK&20lR>L%y_eR+d1qzW~<ba^%z5MoJ4Xj)-<+7o7h-
>WDs=)GKR8;|g=+RiEa+JZELRiZ7q9nm|S4=9foW$s7xNUdVK<;6-*PncJlRIgZP-i5~%SWY^x{I#|@~+O%Id)VbJ-x6<fP-
zYZ!_f0l`HZVz<^%^u9EGzV8YArfC=tXV5oU~Q231|@nf<W1S>2`G>tsh`1r5hxw~#No7W(}b`5ECH&{ezGzFuTX06@Fh7~~
O-d<zt)3HqA3K~^h)1D`UM@Q=Fr}Mt6SotC?`vFZ|-
#L!X5ymhJ;wROg*c9dYRLj=;*2$7vi9kAGF2xt{k(E|!k~E5*f6^=4Y%JBQ&^`Q55=H5i2mVMAC7RW!ptoAfd&?;4?UbAwo~
-OLDt^D~<j*Q^r=p-
3j_&444O%?)m($?IYfaYVq``E<Cz{xCjlD&ob8X9SFLEvoq`+}S9BiH{^fJ`NK^?%s`C82sC)(fjN>YH8TyD~1<H<Z)w(uQ|
#bM}gH`JWG<iFcM3(W89QQ*N^X^>HP7g3g(<#bDn+lS~|;Q|AARLyKP9L8DJ)Saga8C*grxvj)J##2BX-
S9~wPt&5;@#nQN=Cv}z>1c4-FY1!c=ncHr>NA`yy$T&vWX3_r+^-
tWr&Dk>4FAg5gGXOhLA09SEooUCmFt>g6#AigdEW0IOHY!YhWZpudfG5h$}@-
KKIC!#&EZeDj1_>C?yCuicNGyZIZ(hoT*EaK8kbWbI&|##g%Rl&maD!E{6UAR8opquA6RaVH}wC4hL~1noA`W{z4H<SROaW^
xuA3%f2!1%TBqY`_)uHzwlcq|)MqO7mx5!YqOY{MpA`0ywl12aU$mBBR`x(#T&CyYH|C$wkZ)qdH#gwlml|+$55U?Xp*CeSh
CgM8qY<0VF#}$_6iL{yjp;NpGC%NS?r5Fd<oR0S{09DK#fK5e@f-S|RB<N}e#3f00U1f}8`@t*G~Hv-aMjvk2gTY1ky{Z(!#
yeN+pO{K^lztUKb|)1-
3%%;BH!I0zWs4FIXD6$1WbWb=SJzaTY(66^R3T8Bzn*RjYltGp(2A%6c+L$fxrya(4oyQc1OD5AbCH!pM2eDgnl^vXnfTKUi
}hct`@>A=`WNzH*rQtHcqo-sWz&!9`}Q-%PUt4kvd-sjJK2&-
=2@g@c{Kxu1uG$kMTWj$_xI1`)%n^XNepiC`R}Je0)0STz6Nj;$z+T9SsNKa{}x&B&KsBCbF$!;iS#3?ib?cE-
|geN11`UD8>BYrsIFa+aT_YXUzv_!Xs|r@mM<6dVv2Qf%Pj)+M}pq4;p#Yb@sBAdLy){xaQ?LQ=<OgUmw1^yy8<BeO^U%9_2
6>*3rd;S5@uWTjDesC#R=!9#u+&<Ng&S*jOY1#i-B%;fzQ(D>Y_`cWtnN0QLGm8tHZtQsa85USVYeLv`FZSN;Tt;s-
S645924uj2+|WKZ`VjK(}tfJEQ)9<-
)B+IQQ6dhjI=wbX=u(8OLF;DIZ0eW2U<=VHR%>GBLO_<O%&EEWhODI?l!e8>IElZ!q-
Lk<}Kq6LKWqqRP;!#9T)ZxxhY#WT|~E6t2?v0OWklJVG62WHhMUTlI^2pHa9u+Ab09n)yx`RVlV?a2}EfAD*+F3#RG+g@v?;
vS3IioUY*&z6rvPXMRRE)&2P%ULkns(@qw@iwd<#Du9xRT5GO^etWG6Kg9ZG8{kYrt9)+8QnYAXI_P9g_fa6v%Hp}!1;P!=c
Wrsh=WG)yDt0I*XGzeO!khgob?A4b*?dc55+mPG9XPY_8#<+RSH>X#@<6Qz{)Fh6$(`B4!H`H=hkR@QmDKu&6Wj@gF0Ss4GW
~HfHlqFw#+~sx5!pxA*EM-pJJ8qY{%i(wF#usvlbXkh)}q>t64Wxm37_O+G^6jO#A;vNy^@=swdZ1d24Fe5<OK{1Sp5wa|PC
)3hE10P}+j#pUTNZ@P#QS=*fR1#e~SIXoLZZHLaDX3!Z%2+pbW#9Z|lcZQ~%4X036Bu(dK;<K|$`qDj4rgZ<uW^?QS9V-
mVHSSl@3sUvzaKp1*fT%caEX~_%8U<;!s=&i>%1wwfWhH>*mE~PGv!T5mxJ~l~cXS-LT^K9w{j!NZsViy|}&TZv*jkb%KT=`
b~&0GH-
|N7A4<HspY#zSqBa=d5V>Zd{>7nj(Vr!Cm{0(*{yZzE}E%4|F88dq&iyfi$G3x%Q0oK%#wHmj_>!iwuCnjsq8Fywb@=m~^Ot
){Tsip^4LDxIP0!J+Oxdv~Rl_2^ADwYQ*-
s9TQGRtLp!m8z4&zD;e*g{pTj+;fQCh)ls$(2`?MdZAkAOJOPiK#g`j#chq!9N|-
tqseeJ!7;`~Nww)Z%J3%38G~V#?t#BBM1dMP6mb?=49&ZzNcQ=Ry^zrbxNVh9K@qX*)p)GkCc=pYmpdNvTPC!O0Gxi$=Nz1m
b{r)(71s8Sef{?UlQ*mA#a07dlEb5`lQUd=I_@*^yJrU+Xn}<Men!98<av##<FGFY{uz0NlrNiPgY0&-
#AK>1?K=0M{>ZatR2(T%stvF`o3G#X*ozJkD)f|H-eN*f_o_fntw`FezjiSE9!b*Flg861!L3-
uEZl+Vwu#=^Gx$T~pVmiIj+RN$kZFn4s1R90#w_|2B@+~v0AWhF3N_t0{pQeZO0_&C;fVQAt&%fkb=Z8WTMcx*_wzw#fBcxa
P4|bMm9vrP$5%Y;i7jtqaj6t<C91%H5a*#QmIQkOTr4RL<R`Ku8GjN)OCMMF6Mhs)rn!$m+@sm)bjow*v7bHj#Bt+_5A5>1b
w$!R$@#}Dj94YQD*(Nn_}FGViJeSeXY>JlyHIcj4xS3fBS^02MSA;`$;m~2$2Ip#`EuXY8;%FIvfFv#sAZpdd=j>g?s%Xqc7
T=_UyHfFOqM5IlV|L?J4M;dfa{BRzNB9puyF(9&%+o&)uW>i9`Q&nB(=nU(zTZ%Hfo7SecajkKTt~p1QY-
O00;mfPK#aK^NE121pok66aWAg0001RVRU0?Wn?dAVQyb%Wo~71X=5&Md97I6ZsRr(efL)o&VwYtt2kS<55_vEoAvHPcaxw_
&;mt4FcNLEkw}%Ka=~K%y+ew!sEaQ_tCvL7oZ)bI=5XjUv?_~2NR8HnE2OtXBO)nE1lLkz8BNi{E7~L?rK7Xa8M+e1t7Mz4M
&VV2-cK)ndiQ?%eu~hq^oenF6I=<-g+w17&HK-fBC+o=r~1-5xZ5&?)-0naC$H#%qLe8u*+Z#es*<NvLJ$;bDszRz+P-
|gzDJ*LzdZebGL}%TXgpd=k)s%~ypDb3{>{W@!}w-2N;0ApT9hv=V?@4Q36a70C&ELpj^S@K8zFcW_jfn=>*5c5d-
MD9H#A4n_{Wj`lF~K8m~o~t4i(MT6O)!T+f2+SQf3;fZK+f7%&{scP3P0tIW><e3o64X-
nlpojv63L72`rOt}#h8d!i84Cz2`JG06!pNmjwZ<XZ5qML|kMhYhxbrx}$B#>3s9dBUKYT4|!yjMHbViF!1zQU?>~*uGUUMw
0_@8$h~)Rq-
5$wI`EQmHBBfQFtMWVh`qtNo_NiCPbz)@J}^1q&y66wrC9$r%#mYNu5Uo?5|TgYfWbzT31xYl5T+SRAP(94iUC}MIQe$mIHZ
6sYOmSORBweY<wbFNj=6%s!PdH&bT#*JJdd}LdnSsF2pmHwS#6hlLk8hHuZ%QkpsnAvrTGcz?74RjLz?5D+IPiTxgd>rm783
!w7+&A=ZKz7*@73X4ee7tn7y~;6iUD+7;ZMRaigW_&baDW80Ht`wqdGEMLSEkg=C=8rOEw(M-
(V5_4yjY&{?j18nOmgLUJPstL!Kdm){n+r|BAiGNwFmM9?{$&!Oe1Kp`rVplk5^$|S_`3SU^)X1)~U#-
vhaI_u~d~q7&L1j=?e@%zFkTM}2%L0psziFaD1w2zIV&kh#4hW{@4kk3)V+?Ib{>ONipLRTU`&-g+B&xRYU|cS?j$4-
w1Txe966dATE^}rF`T;g1@WeKZx*{>S1$9O|s(3=*CClJBW%S_iF?IB0s(AwkIH)q=xGK3zG$3kks-{DFauG+q?E1OuEc-vx
dME)y3-0RmTb2r)h_@R50NuZwVJ>uH-?xd~VjI@_VW)k^KJIAlTI4x}235P|bG$z6PulCj-8|H-
HD+%ug;RIBYIbic6@uROGv!pWq>41jQ@mQ<;ZKWeyt-
X3KjJOT3YcoVqE5N1$)VjQrk5TcZhyNH;KUCcR^Q_db&6r)Zrd7mb7JM(Gd3e;g+<0ds{VX;@mCuKdQ9p@-
t?;ux+MxL5Lza97=Y)XFRiV|)Mztn8)-(u!*KHi5C^0l`Uit@f{y0%_UgPw5k{)bnGfAXb_8p!kOFy-yQTEf2aa}5k6bC{I~
6dGy~G_pu*TMA9JMh`)0*4GSG*gyC^ep-F}#c?$5Ys0!s&<}k57W8R3-Caysd*~vCrEh$N4jT*usbkd`vq#l&6I-
LNa!J=J}>7MZ*_JQc%&RodKr<RrinU2Gs*bO+oHAay1G;g5LjAQl-
5@)$(;%$USpgiYE481tCs*{Zj?GL>JTPe*K1z!?+LV0IHAa7R3P8<uL9y?$+zMi6!nV!<5z$SNl$kVTXSH6zqQZEiiXc8q83
j$|Rvm1>YM8eMxAc(bE0_^+80T?(L`g1tX?X3K_0}G0gl7qlLMlnA)GAZ%V_RG5Q{y9*gw`+ZyB$5!skA=cFN**?$8lmE)4V
mTHy{Trzhl^FWRH&SkIWoaYUE@Xry)12b$rt}{Ul5e>wUG45Z2T9Rp`eFwH2{<^rnUwkpxiMgvmOEsU`+nV|BqH_)Vzq|T_9
ldFSI$b@i#bnBoPW3K{C$PPL@>ToPJ3fvzMP}0=_bIN97C6W0n!SXrliyLG*KX8SqkjQVO9KQH0000803l9`U2_WsWm+Zx0M
zmT022TJ0B~V+V`yb$FK~5oX=Z6<axQRr?LFIa+s2ab`U;q?EUB1cDCc-Lr7}~cmFQR-TT)4Ka#D_q1(BeHm?XFWX+^8j>wd
s~$$rCr%6`dq&joYq832@=%bwuDrhw_5o}QlWo|&GWbiT~;RW!@4uF}O-
H_D1`w7SldcmjWJP4jFX^`ev)TCQhBG8$*=#VX0SwqETYkIpalFNULwcW1|=ljErR8AN>t?$xV0aJv@V(eZaRKnKzDt*xig+
ia3VlVqAM(p8!*imkUNhr`j);hSL%nl;*^r_s@5mPB*Jw-aS~3S5h4(R95SBjR|Lu5LN<gOigtql4G`Z~t|8RtxzqAV0{mSv
0<m=a)$?D@lI6j@QL1n#POhS+q*#%OsCi>l_=jN?5h<esa5r=joW08fS}Dp3OKNr)R_0!~Ki8qyWQ!j?+B3PU4j$Azdth9!>
!Mdv^L3J^?R*0gEe(s+$;i46?&&e|=KBW?uW(Q2Xm_Wiug6!PeH{@YVjiHy5MRlOKm?qr;2Q`TpC}Hy|lTZ@pa%{n_h(;{`o
9d3Su_1^t@~cQ!mdIlHK=^6M9U7xv=y+3@`J$(zFvZ~DD&zEMs6@#O4#R@vy?=^>7aqvMO=*$?|~XuhgShkt*)|L*)^gyZRO
_-6m70LdVh-zdnV<6|JV4xEJCIvt)Jog5w=u#x-
j9E4$b@O_9>4%*{t0=jv`tFFNy2Kl_dwg1C+ql@9&Q_+#<K?qePHuL=GY<M_2I6JyHI@o_RdV6%tF&!THG!3Wq@TcSbx6nwW
nfK|@@xj^f?a(Vhygzpd$irbB$o>lgbpP<*uw#RQ@B(1BgmS{Jz&<>A7X*@^&;Q0DQT6U0Tpazde{poe6!`hjPc2va5>62d0
&#W`<P#9PrPNn_V!7x^NbE!?dUQBCJ31e-
{tR<=Yl{~@eRp>B>PQIu#ZRY0`24;t)N#8TwV6_Ce*htuB@a%HUmZaskKSP6_Hv!4(=^F@zZBV`twz0B97^78VeJz4Xp+q0+
tDhWC+)o`JZ!rhl958gQG?ciy2<j75(t{#-
MZ(tok>5AaOBGKKJaBci;E&U6|H&|FD~Nobv6exl<zT&U}B@u2(9dB)G3nLv>Po!LBn_WkuKn$CHyMl`Er)9D&b8wo3WqU90
fiI*&9vs<looHVw?a0hU?LLCBEDq@E0Ak5)Xb0J&=Nkm*B}r(yx-
$s91p+D+KY$r)050;K6aW&?(H9a{$Jd<*Rh+(47|10&E!;Q=kgmD&E8D<zKg*?I`*Z)OIiWN)fE;Pr%kLqPsR=f^LI<?}_g5
b&5d?d%$IwrdPxVFt#IPs{3Ug|2kS`H%UI&?Gc|prsI#u%zVYTKLBM%l**>l(Pc8rZs0pb*6mnyBz*7h_K70baXz_;^JKKVn
GasYASOhi;(EQBWH*aZu}qQ)UDpa^8Jo(w+WUQ(51#uzYH~;OgrkrGiB0P7z97okLqUi)hz##1CMn`&$C7Js-
N)b+N%0b;7=-u)5GDwS4G11|^rv{XPS|kw6hN~1ce6k#3-
Gc0Z5FZQ0Sa1g%;KeBK*932s`Y7f4kKV0L8nLA<uBj{m!Fo<hlSnzS(bfVFGsv+r;SD07USmQHMWuI1o+%5umThaD1I{seJ_
Rr4JL|X<0otIguyHC^n1awO1L}fXV(zuAUtOs>ocgTi;U<01IcEubgcofy}j+Sa#iYbvr_e*(0Fpt_*I>YgR~zVy}P<4USe=
~9yvU_&RFbP<8Iqj_`p<Fxvt&0b~Sh|i(1goNumq5#bCcRRKO!Xs$N=hZ5ae!qc-rwn^326#9vxNa9g9WK!b)ot{Y>)6q`~x
_!%~{X}qZ0ron(xAXLjVeQ{gBY*Fd}U1jxPLYJ*zQa9FhnpXVTAkzI3HR8)w>EyG{>Lmrdk5|cLq)K%(q}wzWWILhyo*4w_{
4}`385YHhiP`x|P2wj?EgG!DLLD4cl$Hh+&wuQYpTCWIFSfVMu6P=qtru+i3{(5*dNzxgY(!JQ1;55PDkomG%zDGpLMS60U8
pQkG=Mb*KO2NwUs;bOk))MU<txk```_{c%R%E&3nmgvqsaCL^-
5_bYq+1fL%<4*Ch2%pP8{UZW@LjuNRX&B>AmB!YU<gq$5p+(^>PA3s$;?SH2M|gnx&D=SD0*{)jNyee$R$}(WV|jGgpd}0L>
x+ibcGf#~)$3rOI_$%Oo#S&_#<?%c@(HTE?qu^ni*U{_6dbff-
N;x)C+=q%oz7Y3A}Ep171v)0ya7jfnb&n0`ESUq$QFXndWFKMFQFBC56Gy)$q901CEGxE&Qhe75gEN$zkde=vV+O1getXv~m
H0Wf~8d8_t?aLCj^=#<L|Alu-+vKg#@d<*Z^7)vAy14?)N72FgAO9L(o0ScHGMe$|!31>gdWd-
E~lO+?YJ6G`Hwu(XxIMGCR2@&@##QLnli?S@lkZHKQ^eXo~gjbbfh;cewvckltPXP>!msvJT;)TMgmjtYA{%hhgJ^v7WW=W*
6PTR{F04+H3GbugNXE$JB@Y&!?l$_@!HM;~B&EF5T(JpIABt@Q_HdLZzC7J2~B6%0%^xlJ<8qC_vsN-Fc2|WJAn!uwb6pg^F
f!7SU9AeGDv}tl9IDM2fgEYrPGuY;HSOv9g*c;BAcY`{u`7u6E)yA7;g}61Xwn4ny11yk2(7^I=pwD4<IOa#RIvn9++Z>MdF
)a?q_!#zvV|r9;!%=Q%Yjog;TN(}9<JlRV#0{*BK3M;<G2!Pg8xw^395#ll@njKS&Jx_gvrG;9JmR0l*f%T=@m<#q_Gd>sfW
>l9gqO1^lAKM0NqUv8;@K!$<7Tl9K@C&8jBiiDVI2<yvKTT+R$gw1Zw@PTIuyKZ-
_7r}Sf!9Te2ORIl0TxDpE;s{fCo?^keyHfkT&C{Vtks^HjZbr%Xs|Jtxt>o5zC+kfS<=0ZC6}pGtyQP#o9!3%IFxY8U;Q{F0
=JwoOr5ZhA>nbYW<ori@s{uRy~XS@U$BQmbnMah43;*F4681OSr~@ec#%V)Mr*~Q4$Nek%vC7wmyg(vr(@9$$gDHxxz)hoPX
_j;YQ<2TTJY@j(WHqC<1f25H=EVbPe!(V2N6mNuFkt6vhEA?lq{Q1Qe^q4Bp<j77b<6fJ@7xtX%wOI!jlS!tG%Jg_iV+Pa_s
<IEc#FP_x)1DbhTdj6`JO2xA^y0Uzh-DuqE`Q7rit8oYpF_<2+$iz0KjS3PCSRTj4hW#33t{)yNctn?yge4Mtl*iH#~N8!6~
xq8&o1a}cyEW-<jR8e5BWiu&~-
Y=yv%@V+iZ~!9ZH?x{h2jt5+=z{gkr=ywD^c2L&5gowj)uJXQ5$i;Wj;7eqV>GC<3Tq0DD5{MQJ%V=$VxIEA;v94c>gi8$o}
yb)nCRnASE6f~6)s%%*d>53c6_FnAtI)kk<U#+x)|rlJYkl_>H0u%w3+@8O(g{VN(v@PBMQpmBn4%tXMh5!b);SaUU7y_(&>
~WA_&ob=td51<%GgywOPE~mT{KN(#6#X)PDMjxwE+L0nQaUkbQ-LlincI8kMWQ;S<ZCNL2!9#CRiH14J!(oV{ipVYU#|Z(#`
3cfo*JMT>_L6c+fNPDXiJB;0z1=pf2#L=dsJUJCTVBTg{5>VznSODhVgS~(*6zX6{E#YLYt<*=(9;>j<l$U|gQ0+D*fiUaqO
#I%Aq>w~)c{RdmUgGspJy(*1^<)j$GgGWEa{MF;yo8rqIH|`+$v6{W0`**$$4&${83Xaw(UrB_wzq}C1uj6FN)Z08>0J9x8F
u;pR!hHozf@-Lh%3&w*N_0dKOOBZLpZuDP*Q_O8-{sS&n2_y5)VwWuf@jTq@>3c$A-
bWme13@Yhk~pV_`L>9rE`R(?(VHAMq0>uW?X!fQ!1EhfGtA9z_&-
p>MJ1Su`Uu;pWh<1e~O~Ha93kzYQtWIBVSsqj2(W$UaFbdIGY2vCY?6e*fMOPE!H{4^T|kmUlY}L9#r2oN2S+3Lf-gDV;^fG
{c-=OJiEp$myXo=XspWJB$wB~<S1UI<=dO<iU=eDq(>p$Tr0Yg#blYG4Qz=a_>~ljmRxVT2D)cSIf~_Xd)6%LSEw;qOF-wH*
2h`8T;A@XUAVPzvzLzRPz#@2=C)DF_YJYKZrfw0B?{CU%rSc;+)Egl*w$h_Pxja!C1QBVV$8ULWvfIFK|YQb<7DRaAbTqmz%
QA-s!~xyTT^^{#VT92ZLYw(M?wxfcd?^~{21sL$qiS3qMl~EDx`|<jb}-mYZ20hVB7JU&5WB|&k}KC<Z70-
4AwQFj!%BHSVegTAqC=;r<eDI4Gv-Yl;$hsTQM2O`GiJeTGtRZtt5>qz&OuJqs2Qda6Ebz?GoK96+zXxuE(M0c=&^3y8=j^<
=Tg#BUY9lhOmzGDvXTngqkD=*Y7oRa0SHFS|qWeRcf4Z{}a7A-
a;xMJ>bQ;tIrf&x~?Y4@+di*ni|wQwcCd1H><y@EJerXm_yWDll?=?JwM~zy3w@uX>^9Y7l}GpLI@W0-
*nZ0NrJKK%C$GzYH<#P{j^Uq39aR9BC5h=(W?DOJj_F*d+AhDuB}_gZrnO9a*c!p>Z=0aMCnx7Wu6Rddf0mtu?(j7?$^E?cn
g%RGf}GE^x=GlySL5A7;H|4%RB2$L+bURuF;PhXF*mQ*tsrK+cs)30N1oT+Oix8sy1;N016c<w;|EGbOObzH$nABqzmfdd4|
rk^<F}MQ2VSv-z;4uPo6vx;VJx>)n3$!o>e>Y)7Bk1?CyDXA}#@uQ>OfO-*VgP4zwoCS^Pm-
<F=w&fR#4&@7xEDoGozYu!uh;j(S|>w<ayZdlW*{r^me$X7PlIvv9kr)EnB=!@G$c0P68t5iVUs@A(7;`X6(8u-
W;f{eecNBdoVFC^+Uv=W=b=Th=eZHgRFs6I)Fshw4Ul(xw0(XyTs-
%U3tR#YnRwjH&GO&(rL>O|EWkRa5;KK4TN>G%wt=P_t-A8^S0sUgvpY9q|qw8W;RAa6&`;8pRt(1nR}FTEd_MgY0HKYc%-
Va7F%J5HpD28OUcQnesHbuQG34x{Wa0+l?7kLul%BU!`^U2j#UHAcv2BI-Oowt4uwo5Kb{K;_TL$f0VS7y;&wZc;qv<R1f*j
;f9^WB+s+FqdSSLD@sps8Ut;UpYxv=Eqz6Ut%qp=-cCjiGiiwK3z~81t}y#4vm@&ngOgv=V)evwknJ=bPL!E36SBg}%x{u-
{cNLmAX4=>;60U+VcV@ooo?~g;?iq@8a3!uxb%G+^)dN|jq+Ra1UebhKN3d+jEok$l`ejLTzxAAjME4qd^{PDA$R2nv?tOmV
+q~Tfc(ipQCseO($hrh^^B>tD}J<9b)zYQVY@wBID{DPQV9rZ#jYP~;!@W1k{t)@@6wfRT9p>_?i0;=6f0)`7D<2{4f2Q?f%
IH9HF5&E^r*~CM*18!ASnW#v1Aq2F$mYFcq?~LO!(5{G>ls@6pf`6{{(8rFdj{mjLJy-
Xey@WKHwuLnCf#bkEC829jNgsmpat`#;V119DZ-bqNw@PsueSkE-+4|3=l#<Z+0}F+kd8|70>b|(tr--
&%W7<XZdo2rOT>0p(d<>LHV#*ca;*X8DW9ZGHP-~AEpasQKPnH_`tD)q&JM?q-N7hfoo(_=k)3jZJXJKB-
25wbqFR;<pn5q_6Hbte?(O$_#H!gqJN6|zy8ZB{uronkjgkR7Ru|0Ub&|w66DD!hm?gnXd7kjLV|OpgM~uu(^sOfbccmS?aE
go($tNG<T?u>xOcl_BuAlk&<|e3S`t44Nbnd<m(Fr_BGJ{G&Z?{^?`j4a14vZM13{vpj0d5-
1S;gnth{vQBpTC+6tXSy6N+?n%<*fvNeoLOK`Qyml5y}*A2Tf8la0qvRFRKx#<3z^t#UEW+8Dss-
c~6@SwNqrbImWkQlW;DJC>!Fvr#;oWjAb%4$S{2DkQ>Vk-
#Rmq(N#C6*vce<KlLqMR&|VXeV*BTnUL5k=bidbK^W+t~#yL{decX*0!ECFkI3NX>ta8Kz*sEx{)gNMNp9-
WkhQ4GO{Q@1CKlk1*mMW3Z^H6v=_nb1fB*8eF@D(#}6cz$$WZ!7m#PYr@%0ay`w11B{vjmiNqH668XTMGwLj&W4UC=i{~6~*
p>5yhi!tA>}&7pK0f}r=}|d1<>z?H5S2*Chm5wmT(8(wI`FD*&tBydXy~(MTb3b~X|qS6VNGT@<JdNHfg$uX+F!3Sn3`eK-
|RMG=)o5<77C$D(^b2OK#45yQX_D$#b%9}GN5XCTWMe43O0s2P;13rchs*7cs+i#LX2WIunaUvaJe4i22m1}l985<tj>!oc-
`7i7~NXSqXRLXG%Z&7dW^oxWQ59pq#5;ozyExv|KjVfci>l_{nP3qIYg!xiL^)-6Mhz<)6&l%2;WFWqN37j)jNs+6x1t7-
D|OVF=%MLg3rm!H=4UrZw;;5I@%?Ps8jD`yb5sOx?&Z_AB`$xuqxhVpq+9Ba@dLdNSvm}3A#XpVWfb0Vz;ovonPwAtfd~@&h
bJD%hv=#9@-?*m25*ZTzy@#@7pS76FZ|-E-
X{oz6nNyiK7&uW|>UzDYx7K0I!0`Q5B28XfMj1EaY>9%C;M4sC)5p35ukn*SWpr0Nz}uvm}}&;z|bt#kTAQJ99?BrkXS?v!!
7*G!}ZR95k+zJ{w-
F=VS$6`KtC#@uC<kL*2#rS8UHcT4f^Ur@TJUxGoVyZZG<xz|(dxn@YAd30>vs)fEdb5LqW?aXz=FYkIFn13w$2tX8Q4^pv93
yT!)^9*Z<*h2BF7hMDCiw$nNwnhQ0pvMjnzudbg&KQBy!+By)vjRt|d=|%^lV(Uxq`LwkieGzrc;bhWk=o*X2mg=Lie#@mrK
nv;s0FxOHu>8BW<^QZ!zm~<XVaBPevaF|;m49yU6qwds$-g+mqw-
njay5tCzU%n=9ZgoxAgpwVE5<{8AgQis!6R?h*>!H#Va?K50IGX-YcnFWjmeo*df^@xnp-c_?7_FAA#S*JL#TjX9J{NYMccr
wc>|=y5nKC(QOAj6sYY?)gBRfz*AY)jyt)Qkl+M$YViDW(>o}B>aX9=L_%_|uEkc}T`%)U=RT^SS&x8a#aZ1fzd<`$@bZR*g
j@z}7cNd&0TAUC9WJD;rXY2Ir`tF*EfunjKCM5JaDzl!=W47=S9+(7lka?@pGk(+6sf%|U#&~^VrD@2oP85Q`S5BB|LrptQP
opEefI6O~|B--
;8;?KYN<*1jEdsA+n&!m{7a@Y{PULyRV61Z4<({L8KIyJYM!m_LkCLhxT_77%kihV{#d>5`oqcqOt<2ffsB85TqMP-wdB)V+
(H@E2+1Ua2T9`|DwK%@@l;1CI=ko;oY1~Kw)XCK?YGSYeERkTmib$UL222#~vw652W_wXQyNPcL?fx<^<XKw4_}YVsL%K-
fJbEuic(=s%A^P9{{IBS}@M&4@un*nn#TQ_eifqPqAHCRL#j_bh&vN|5;L2a#M!WqlShg)}XSv|(LGiADAs^~2yq9eP1oKpk
>b7@qq2o_k>chLcQzXz&xTpv2@*Y$%U&cAsrTP4bgsZ<*gcV1;V$5mh6VHxqT+HRpP?jkBK_F+{Avn-HLD~5HmZKCOOnGORy
+B4zKN2uilnHciPqm*JBNos2l>|_h%L~6=E^T<ykERs@KB4(-&@~UAg?hT-
P?wM8Sd<+00`bT;|I%BPHmz#Tg@!E`x=5&^X`ap1c+8O4I(kRpel^QLJHX&o(pY4|{hQr#AxUH?C8!W!Y+eL$vIA2}G+qvLN
vl4z=i`2rwCLi@7DO-
}&KXf%)lPbsN<QH}ZQ7_HE`#(PB`v{(q1AN~%nbX;G#lz1v?QwfoZN@r)+B6mk*Xk}PRrSC3T40%MeL5=y|{qc(MN~*b%U0K
nG8mXQ}`uXT{)6=ssY2KSY+f#e8+hC6$=O5hI);#&^m2O7Y3@X>MuW06{Gc0HSqLd{+fJhtAtwGg*skT_U1+dn0G1)N{OdSR
I}srg3655+g*EuP=Bh2S)~pO`4=WI0bTDH{BNnZ{|vnu<avBqn95+st!bMr@7gB-?8nHbQQ2&LBWItDZCn-
6V>84x)#x+fMg%%c_<uKQRU^l)AMnz`O%{JiH<SI@ioU2sMQL6`<5hRCPbj;7KfW$jdM!L`4=NX1rT+fy795s&^2vat)~kXG
C=D!0*o17fTozbGDR<V`<{}P~bnIP7sWUTaHpQwRuHlmJq`PG?QF|gr785Jp#Q7vz!F1*!*0b#VYF+s>Iy7qCi&zYT4ANjXh
JzkiCoKIKD3nT!pL<PGKFsIQ7C&4$*K4lBiQ~-b0w7TatKj+;lec>9_iTh$d$`s%j@#%ecLAHR*g-
)PvQ?xQf>1Vuv8GD49+9n|jU8cDm_94tpi>JXhK&C%tLqifopll+Rssc*A~tAd7_L@E!-vGWH4jv(88$+5zh-QTcWu{ze;F_
^w#V#V=0e1nkyO461gce?VXHpup+9!yBE@xI_Dt=B-
o`PE2JMd;%h;eMeLU*@uqoH5zVy|&V}2$sjcLTR#!Y#A#(PKart<OIkk}yDGnDhHdic?Hq6%7%>Yxt81%v!`Nx&enXiz3zBs
Ae3%=+$I4~^A(+AOsUbzFyG?rRtuhgZ;N5*)m&h`jBhSZ0gK$W3?|U_Oju5jD6M-
Pz2(|DXRp(C6b%DdE9q+WL9Hj|AYZ@;O@>iS8^e-
gl#+nE&gg9M0U=uJTaCaie!7Q*Ba~hqvQYq%Qsu%)Bg3ng06qzrj7$12$dKN$}`3z<a@mB3)1)r+RYGfAGU8f1Nn_6P`G!cb
JF^)8{;#^5=5c4e-#JkH0+WKbI#>`emv{t1<uIJn291NwJ4|&$WDCB56CqZGLS^%?m6(=iL#Hd2cp-NvQ9WyvWdH$z$IW@`t
zpWRuG$ANMY4D&eGcX91tVv6ocF(;DX@+(QwZyv_3T;6peM3_f}p*}2YwzOXE{d6q<R=EH@3P-
aRqi!bN>0~pAhGo!z~H&j&gc8#oFoAfoE;Aq314kTOJG-
2H)y<C+X@KO3$GS2K_EiH(D{l%8;wR7p}0}=yEe4eSRH)V<05do5#<q$T>smh<Cv?x!SHA%-
SCqGr&%!ApMNuA8sT@MUDVFf@uUc>?wHx_*veck&S6AfEf(94kZ8L6ABa+D#LaMh6uZPLO^c=Dq{aKBNHY5W!=s&m&?-
KbKt8+;2VaYz2$JEx0S0vk*jVhai328M}3M0*aJ_pE{s_krBhTqc|GLPG$R-
rZXb(_r2kWj`nsJmJqCLCbsb?ZXCGnPMtsL+=pR*lkpS<-
y3R0{+mwu}bAAgAIkSlI^M_!E{$lYOtKd=x4ZXcQ!!oVYb(wym!;BX_Z(x^~DXq0Iy6mw^H!8IJ7G~kgkZ2cT*9I<FO)_6b@
uYp>z5&d~{Wd?(O$jSZQasC(jLUYfYLb?CASI9;s2wvYxAr$muu*q;i9HsNA3$73%b|5mL?bZlNPq9x}B(oRzsNL3+ami1Y@
15T?&)>(-K8s=el2WdkBRqr<RG4r^2H9npA8jw_q)bCwO=F6hM*V9Y-
yS3Oj=UwJm#PkQN+TdtwTVZxPlM!<Xc`Jt2=XVcEUdt3~~o8(ds)XnY{V=}3u;pd=H(b!iCGulNTSpc}QqjJ=_V4T$+Fs>pg
Fmw-mQ231|@ngCi1uIk~+Q#(|`1o(EySeN}b}xXDv1`cVo6$1P<2iVidC}RvZ*4ovT~m?V9JI*~`)`g8)kP^dow@kwbVwv1z
^#(#2Xr`xPMQ{m5QL3q)qFx!S>xdPhS}q55lAPJr}*MmkfIRp+9!jmE&odI2E>E?NusE{3dkR?C1tN374~&Z8XK5CdqgI<9>
;Ib0+$9doPv$~VDn_5mp*yKCn%E)oUP!^arx!jK}D*@ic6>l(R7x@s}8=Su{aFfV36|B>GRLXYL&YdeHHEY(Su^!MOdNIl`N
`(dvhcfZm<SOw>5Be4TyWM=$N9j1ny|NSdYg^QM7f>vqnOy5K5-v(Dj-
F;`oZquvykAy^g<b$ue)r8qX)A^P#FsxDQwGUaQYAetH!;C{Of-kfpsFXLAsbiDCDQ00#6iBt)kTMovqxB3+6SBOgZX^V8w*
P*`~8^M3;I)7A*3jw#`oZ9g2o+5ZXG00WT1tuO)c>NNr;;8WSIeG`k$6%(U?cj(kH=P_x{tF^=f%(z2U0~20pzN@X)1I>2OU
eUH{Q&U}OrZ;J91M~c-
O|3G?mFBq86bI$1rWt;?3HF=c>OqA^<oE)=WMM^e__P?I&Sh|govA5o#NFkUpkXl|VWyEPMYB0fJvQ(&+P{a`zK7er?<(z{x
$j`@%1|3Y8bhB(`;$pD&oB>Wvf`;2v5omWHnL5yD;-
d&yH{vv*JrfwKPx7UxFVya|49{huES_qZzv$+>Wh~4mx|!KR}Gh~Rl7FU#*5hgP!0E7WYLXU?~cDeKKb#uW$&O+;TYwP3i0i
av$4Vu5MgH$oI0yYx7`YUu$ymv4kFP59cVmy2@4e&@FKC09|;6zc!&;dez7~!4M8dU(f#D>MkCzB=||(MCh+nX7jwDzZb`q=
@65^>Vc<AB5v97Q&IZhVw63sSFZl%;S}?w)q*zEmJWWQZpGsxA>U>OY(N1vweKHo|@o`rC@PT54E5OF5gU<C5`OX2>jo;C5A
U-FkUqfR0Cw%_bQPc8nbaA`nKevh5AU@Iz+{8KFB4GN<2doVd-
;HhGK@;wA(~!mQMV&kN{~lPs#zaAqs_0H5@1F2CL@V`1Xfs&NIdo<c!@s}Ye|LVtJb!&ULUkVHXDaLHV!{jSw(V_rnvA34V=
?`xB*O6k6$v&LL4X<+TJW6_U1uf8tq5K+*g$}K<6tz>?Nr3(W`?q|fuTBWol1X#L9s)jS%gq_qUUKVipZWG+!>9zrvQn*8Qf
`2xwmh)2KC@e#%iev{cwvtrDnl0Vp`qr{j-|q_WCTV4F2Bj8FOrIBt;aRjqh-Hesnfu=hgw^-?SifcAVD-w*O}T?5%{-
t9WKwW~rGm7ME$~NjjZ+>cG80_2MCDxq$JlrRHl3bR4CH=cnWSw?_x8|H1FQI6HaM?s~16jI~s?slL*3fj=b2?Z+fpjw}pLQ
o`VtY56qROEk915W7nTW@1yl{G@&gyt-
=16GN*@j|t!lr&VNH6_D}}O6llhhGo{}wrfWXcp^=4pu?Dr4sF^Rd5Vb%Y&e;;*%Nv{R9&)Iy(nVE&xV6--
Th;~dC<jE?+~RELd$NXKedsCM^P{9eCR@%v-huf@Ov(EH#fuBJCW!e+p6jhTG-Om4er#T#wsAqo(=AF9Z(6WOxoa1se<YXT}
uEJyUL*k<)s_(cv9$iA>JWe#svv&vA2m`;_Ik}RiM;a&1hmpjJfb`h8EE`5<k(r#b9KT5#=PvR3||zgRseq2-Hmj--8KYmk8
k1H#m1OFB|BY3XNidnQGqlC<6z<ow;WNKTy-
>8#<$p<&4$!0)nzl2vWVn3bnPgeH5puPePh9YrW5e2%R`_?d1avVAI)UW8>%FIQf5L`b2NmwSJo$vJLHKh4pDF0@VE1b1&sz
n(EK4skDuTzqFKz;7_KdpeO&4G!!DIf@?-
7*0g$}u3z*;Yq&z?c0_f6hK++rpl94R@9g8@qwP?ZYDnL)a7B*TwA3M;#Y_(dXCG5XLiw*AJjT|hj>EPpCj7m_Cr7&@dNK|f
r!NRl6?4l9iP#~dC+Jv;BnLuSI+khsNNjN|jlp<_|K7JrXeSawp!39A1ddHElRV8PFilk(hxW<I<KYkbDxZAF9VyA*vi0xru
MZtIew@-
|c;91Ee)1!I(Us>Ii9dx2d4%LWb%f+YpfzlJS36&7+fmoJYI{|c(Uwdo3~lD5rKPo5ZRHhKTnF(2(cnftyP8K&CT40iiQQIg
mQs_cO<h+Gb@$1;3%T4*Z+^=?Kbfw=a+Dr*P>k2P%p%|mHnCi&W=SGE2`!AEF+3F`I3}0a!}&XiC73V()M)2ceXLPhB76#RG
#jsHIL4SL$u?ca1#TrQA{b`*4)_aW6sU<q5o3|X(6W0};@@Y{3la5$OESeA6j5}!o=&x!g&48mawlVU<BXOagwgN$T!ORFj-
$k;!rFEfDd*PU1da1_x#H1gA{e*RLYHL!;Ns{6*A@?l5&u1~1A(--Say4|Uu?>iE$V3eOM-
t!jxp)Wro{*surRSQfT`88kp3t$=+qo3LaGh09h<M;4x$%5B4Y7rbbgJ=f!&LI8MR{PC6r3)_ehv1pFEkzDTYW$X0cO~U7~k
(4E_+g==Bj*qK$-
Th!o{=RPYQ!(<uHFr!y3n0AW(Nl$vfGf3@#6rC!dWa5k_|t%5UEb=Z7rS`Bo)_w!zFcY0sAP4^$Isb(Y5kFQubBEOIp^ChxY
q6!QMaT!u(Nw6pI%#z|jt};uK@h3sF@NsoN;YXfup7{vGE!VwXuR4!r^s{H4IBi|<tA8tVSgHh)g7f!97_m%xsQ|s5c;Ag!L
Q9d#(&z*Db|&Er94sxCN0404i}dy>lT(WPmTT^%@@2lOH%u06Wxw~rQOiE__#|u}-
SI$K>;Nq<zT|U%kvLPhCeNbh?iA%=23%jw^CbX$02?1*{8@N0sCsnt!6TlCg`^JuPq_AC2TCsS$d6lF{|8V@0Rj{Q6aWAK2m
m2Yi(PR|r4qFQ006fJ000yK0000000000004ji00000b98TGYcFPDZeM3*Ze?<5V=i!cP)h*<6ay3h000O8Ax?{3TxdDTHzW
W6<mmta5dZ)H0000000000fC1+M0047zZ)0mOaCLHNW@%+|E^v8JO928D0~7!N00;mfPK#aK^NE121pok66aWAg000000000
00001h0Zk_W0B~V+V`yb$FJ@tGUuR`*WpZg_E^v8JO928D0~7!N00;mfPK#Z03k79bCIA4`@&Eu600000000000001h0WU28
0B~V+V`yb$FK~5oX=Z6<axQRrP)h{{000001ONm81_1y7x>EoE000
'''


if __name__ == '__main__':
    actions = {'check', 'install', 'rollback-aux', 'rollback-all'}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        sys.exit('用法: /usr/bin/python3 -B - {check|install|rollback-aux|rollback-all}')
    try:
        run(sys.argv[1])
    except (DeployError, OSError, ValueError, KeyError, BadZipFile,
            subprocess.SubprocessError) as error:
        sys.exit(f'操作未完成: {error}')
