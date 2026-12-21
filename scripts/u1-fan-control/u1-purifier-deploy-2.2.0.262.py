#!/usr/bin/env python3
"""Deploy the purifier override on stock U1 build 2.2.0.262."""

import sys

sys.dont_write_bytecode = True

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
from urllib.request import ProxyHandler, build_opener
import zlib


TARGET = Path('/home/lava/klipper/klippy/extras/purifier.py')
SERVICE = Path('/etc/init.d/S60klipper')
PIDFILE = Path('/var/run/klipper.pid')
VERSION = Path('/etc/VERSION')
FULL_VERSION = Path('/etc/FULLVERSION')
SUPPORTED_BUILD = '2.2.0.262_20261207151246'
OVERLAY_FLAG = Path('/oem/.debug')
BACKUP = Path('/userdata/u1-purifier-override/stock-purifier-2.2.0.262.py')
STOCK_SHA = '91c9743e61296ffed733df7c0c91710de055e574ca60370273bdf60b12928024'
PATCH_SHA = '4da0d01f9fd7836edc40d47ce15367750d10c72a450738d11d97c0b9056d48df'
IDLE_STATES = {'standby', 'complete', 'cancelled', 'error'}
OPENER = build_opener(ProxyHandler({}))


class DeployError(Exception):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inspect_module():
    version = VERSION.read_text().strip()
    build = FULL_VERSION.read_text().strip()
    print(f'机身固件构建 {build}（V{version}）', flush=True)
    if version != '2.2.0' or build != SUPPORTED_BUILD:
        raise DeployError(f'此安装包适用于原厂 U1 固件 {SUPPORTED_BUILD}。')
    if not os.access(SERVICE, os.X_OK):
        raise DeployError(f'无法执行原厂 Klipper 服务脚本 {SERVICE}。')
    if (TARGET.is_symlink() or TARGET.with_suffix('.so').exists()
            or any(TARGET.parent.glob('purifier.*.so'))):
        raise DeployError('当前顶盖模块的加载路径需要单独核对。')
    data = TARGET.read_bytes()
    checksum = digest(data)
    print(f'当前模块 SHA-256: {checksum}', flush=True)
    if checksum not in {STOCK_SHA, PATCH_SHA}:
        raise DeployError('模块与已核对的 2.2.0.262 原厂文件或本版补丁不匹配。')
    return data, checksum


def api(path):
    with OPENER.open('http://127.0.0.1:7125' + path, timeout=3) as response:
        return json.load(response)['result']


def klipper_state():
    return str(api('/server/info')['klippy_state']).lower()


def print_state():
    result = api('/printer/objects/query?print_stats=state')
    return str(result['status']['print_stats']['state']).lower()


def ensure_idle(rollback=False):
    state = klipper_state()
    is_stopped = state == 'disconnected' and not klipper_process_exists()
    if rollback and (state in {'shutdown', 'error'} or is_stopped):
        print(f'Klipper 当前状态: {state}，恢复原文件。', flush=True)
        return
    if state != 'ready':
        raise DeployError(f'Klipper 当前状态为 {state}，请等机器就绪。')
    job = print_state()
    if job not in IDLE_STATES:
        raise DeployError(f'当前打印状态为 {job}，等任务结束后再执行。')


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
        new_pid = read_pid()
        try:
            if new_pid and new_pid != old_pid and klipper_state() == 'ready':
                return
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(2)
    raise DeployError('未确认新 Klipper 进程就绪。请查看机器状态，必要时执行 rollback。')


def stage_file(destination, data, mode, owner=None):
    with tempfile.NamedTemporaryFile(prefix='.purifier-', dir=destination.parent,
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


def stock_backup():
    try:
        data = BACKUP.read_bytes()
    except FileNotFoundError as error:
        raise DeployError(f'找不到原厂模块备份: {BACKUP}') from error
    if digest(data) != STOCK_SHA:
        raise DeployError(f'备份内容与原厂校验值不匹配: {BACKUP}')
    return data


def save_backup(old_data):
    if BACKUP.exists():
        stock_backup()
        return
    staged = stage_file(BACKUP, old_data, 0o600)
    try:
        os.replace(staged, BACKUP)
    finally:
        staged.unlink(missing_ok=True)
    print(f'已备份原文件: {BACKUP}', flush=True)


def service(action):
    subprocess.run([str(SERVICE), action], check=True, timeout=120)


def replace_and_restart(data, old_checksum, rollback):
    compile(data, str(TARGET), 'exec')
    attrs = TARGET.stat()
    staged = stage_file(TARGET, data, stat.S_IMODE(attrs.st_mode),
                        (attrs.st_uid, attrs.st_gid))
    try:
        if digest(TARGET.read_bytes()) != old_checksum:
            raise DeployError('模块在准备过程中发生变化，请重新执行 check。')
        ensure_idle(rollback)
        if not rollback and not OVERLAY_FLAG.is_file():
            OVERLAY_FLAG.touch(exist_ok=True)
            print(f'已创建 {OVERLAY_FLAG}，让固件保留覆盖层。', flush=True)
        old_pid = read_pid()
        service('stop')
        try:
            time.sleep(1)
            os.replace(staged, TARGET)
        finally:
            service('start')
    finally:
        staged.unlink(missing_ok=True)
    if digest(TARGET.read_bytes()) != digest(data):
        raise DeployError('重启后模块校验失败，请检查机器状态。')
    wait_for_ready(old_pid)


def payload():
    data = zlib.decompress(base64.b85decode(b''.join(PATCH_DATA.split())))
    if digest(data) != PATCH_SHA:
        raise DeployError('安装包校验失败，请重新取得安装包。')
    return data


def run(action):
    if os.geteuid() != 0:
        raise DeployError('请从打印机的官方 Root/SSH 入口执行。')
    old_data, checksum = inspect_module()
    if action == 'check':
        if BACKUP.exists():
            stock_backup()
        if checksum == PATCH_SHA:
            print('补丁文件已写入。')
            print('Klipper 当前状态:', klipper_state())
        else:
            ensure_idle()
            print('检查通过，可以安装。')
        return

    rollback = action == 'rollback'
    expected = STOCK_SHA if rollback else PATCH_SHA
    if checksum == expected:
        print('原厂文件已在位。' if rollback else '补丁文件已在位。')
        state = klipper_state()
        if state != 'ready':
            raise DeployError(f'Klipper 当前状态为 {state}，请查看机身和 Klipper 日志。')
        print('Klipper 已就绪。')
        return
    ensure_idle(rollback)
    BACKUP.parent.mkdir(mode=0o700, exist_ok=True)
    with (BACKUP.parent / 'deploy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if digest(TARGET.read_bytes()) != checksum:
            raise DeployError('模块在准备过程中发生变化，请重新执行 check。')
        if rollback:
            data = stock_backup()
        else:
            data = payload()
            save_backup(old_data)
        replace_and_restart(data, checksum, rollback)
    print('回滚成功，Klipper 已就绪。' if rollback else
          '安装成功，Klipper 已就绪。', flush=True)


PATCH_DATA = b"""
c-rkf|8m<llmF`}7-
f2r8d;UoFLxbHlo_9`G`c3X$5z^}lV&uuMA>X4QAbK~eIEaN4{%R%&v1`&Pjb5eNaDu=Bqh0R?yLW39TU4)EEc;9V0RHNR#C
k6=F#<axV&zAQPTF-H*w%k;h(ix94)+#7xG4{%{&RllW4PC2XU?T`sj3gIXW5*#-sNar{l9zulT3$bq%=Jugkz4YH-
8T?@NI8z2~*sQ}10g4ZLYE3zy+KjFw65-Py@tJUn?j@XG%H?cP&wIGqRH0`VPqQ5*u-
{JA&VEGLNApNH!^j{NxS?CtpY&C$Dm9bA+`ehA2qqiF6;Zv4en5T~64zuowoWbMuTrT5HR2a8n@`|C}N16l{HTlo9*Zs{+=3
2QZpmg_j0b2`p125$yOqq3v`!+?(SIJgP?bxK0GTmn6u0Q~R8`8)UoyaWa;uQjS}ec&<34(t8R*{A{&p!aW~_czg6XM&r8TJ
2=;`sn@J(fIuAr@_VeWHi1!dUyU7BxU$+;F!-&_d6@-@!9*+krniBCfvo~{On>>*yXn`x+d)C&BfsI&Dq-
%r}%Zg`z{~qPiGfDu+GNs&rfhw3{OXciyx2P(tOQ39sK>x(fiBM7}wLu;O)`R4w6AEzsn(qr>8(}8MqX(c0RZmo}CPj*~)!?
3BoWq{=r2m2kme*0n<F@U6)`Gm)>se=*REJqrtm#F_D+$1n&@sc{#iooQ#hzhNI!}(cAI6;VH*-
GPG$LPV33fr$_H#kVrG1)8Xmy#o*n*DnWcc4++SVK^e&I3j*}$<lk^&or3TJU~57-;Z)!pp1mIxObO@h-#8?y-lOBu@W-
Rk@Qf+&%fYBX>8Efxu^<o^BPXAL*jlc>$`i{)FNMTOgr>uj@x}0Rz~<A<*;<V^KYxEQd_5EbKl=H60G~fJggS1ty#`ZCjgKJ
YY0KlY)7L{7<nS#vZmc$OI17Wg^J@|<8~LhNn?uX{8up&z9#4b0e>Yx-i=ff-
+{?DjAsHz&9JOc_sM{$1lmfx<+qDO7+nMy^3P-
Ly?*d;Yb3aMEb1|yd{&M6`ZlVR4p}5B|f{FFUW3;m4aWe_#v$nSa1r6Wfmv9OHS;23KzgW!!)+PKUn$Ov<Esg?z5VA9##lgR
Cg5@Lt0u<My^ICklJLZ3As-
0NyYv_R#M7#n|CMEqkSdWu6n6X3<AAAm$YXt6}MoXE(c(njv{A2c~aAwdQCf*Wk88*v7b8xMB2fI)Ib=Pcp-
q)bEJKi@r!Fm4y*xIFc-vCT7ZSda*VtQ<oQZob}T!vYAO?&`jJ4U9OUl#sv<5hGU#Qnn#@%d9Y`Gm}j*NpppP<BMCXf_*P1@
q_@zEfn~O~gdP_wHerXmaDn(_23d#;e;!|FsWdLNrQlHtT70yBsI0Aehp9twEM?sBEgO-
&b+}x$UDQcQj8pic}zRNZrF1L_2*c2=NAy;q$~KMf|a;$u+p{6Yz>s@e-{Vg!lvyDhP-
T2p&xIXMes4*mActK(hIFwLvBe@G<*cZKBBoG}Qj0HqQhD8fL%ey*~9WVFj!_m~=0?`W4*Z?9&S7FwuuUkD^bT)tEPJHn2%U
W87l0!7(zO0G~Svc7Or_&2JZ=@5NG}!9;T${B#4JFnHz7ZpYa+7w%^MYg-
X$Cp>2zn=|ODjg0622a?rUX=@9h)oPinTxYsm?KJ;8q4Cm1V^?)14$^)!<>_i?c!|Yf`AL^&+gOWjZQZq0g%3<+oy*#tYgdK
mX;TdvCP_>Iw;1eq2^H{&ud0`tTx$k__b4qq@fX*ma>QS2ORyzTn4m$!8JCT*V2Vy@y7(D3b!fb)Ii`M}QXtgGBz<w0z-
}?s0kX>Kz=keb!=`Q`>olqPv%V+$CHacaMkSNaCaV)9@OOV5Ovibvri8RbV?nkPs_&UXfXq*YJDg#jznrR*pQ}myM5#rEb=a
thtBTUnpyK&22ju5hUgt%trB20D?_#rL+h^F?&o=Y9$7I8s0WSD$f~#`sxhT@L5XwkX7Aj2?6<~?M&-
(7s7xtq`Bx$Ac_66pS{a^C}vqfW33n~&#qom_^>Xpn)mT*61hk!L0Ps7PN+c=~@4MsNjg9M4WCVenmR!KeE^?2TIXS15Zl4@
$O9f|&&a>>%9!_P74KC5*X!Tp{s{i1C>f@-c5Cjo{<0wha+weUZ|b}Mh!tgnJN2|*Vv*LAIL(Q4(dZ_oouI`~`X*9go&j-
c&PJ5L%@xST~M5B#Y~*({ukxs`}0Z;0t1%igyoxgnFAVDd?@(GXE-6d#Oz>qk(qUBc}s0OGrS11jYXm-
3zYqf^qh^Fm@qdK3WbSKGHrUkHaRUkJ_YI00lE+*h`PwXbjC-
70H|L{TF*fePFV1WN+W8UYH}7kU0w^ci<Q%w+}T1e+xltGQRO;?|l%54h1pcL@=9HN^6+!iq9$#E?n2tn}vYy9;mLiXq1BY{
m)|pS%T7FkVH`Jn)w}PPrvuW&2+hm+JYu=u=xFjb+B3?Eq-ONk5a)lltrmEG#}9e1($pJfr52z#{qkt}*IuHHoCiOScV$Xjx
09I)F$%#kjq<Ag30yv@>d2Ph=cF_QM*-
Prjk31g0&#YQWhNs|F@*lPkf=tE3vFx+bc@R^P)a``GGG@}75#KDGTZw?o;*n`VW$H7&M5yxk5KC`VAi@^GNXusa;{9<2^Xx
Nn=ovF_92aE$w~HyqPmtqn)HrLB>HcegYWw*A=|nZzxujJ#O?vN3<zm_M0~;c7fs`d9M+Z}9YsI{ZB5pT*i&EDrHq)(!e+Lp
y-QGElgWvni5{OM_{69j^WPINIQ4u@2EHfz@`WV6ct{0%;7H25T!f#5aQ#G95X*Zr|1KrC60CGx+3BCmDZ4vsMuv0S}-
;Ae*iLAZf=<#rRa|ZQ{@8SN`Nv(-r+AjzJXwJC8BiF1d;3q^%^HHHhJ4(J@*#IrucViZ;thVCjw-LRV|(^;^m;+PYy^^(^wk
GHwu9<{mH?!pfZVi1v^;!c`9JyEXeU2|JX;MrP!p&8saBV#aL5`n^URT;m~M%)d6RaO25UizKKjZUc(IoE?OXMI2oP{1#ZEm
sJpl(KLj0fQNe(y2t><X)%M>FRsNvnKa<h@;J&4|C!E`6{T={SU{mBz2eiD#Txd#EH+eaHVu+64yI!fnK;InM^nHjakvg)(H
AreeuDuop&5Q2C&4m_jO$fP8}*dMY(m*L5|w=;wgD@>^cf##bt$$pg}kTmJ=9G-
Y8irg2rZ7`g+rQCpr2(kDN4OxN@1!kfEVrnM9ObwJ)sVWR}0VuoB7(MG%XErb3_L)TD7Q(NyIu)q9Z9b^cWTDw8oM`BbrL<L
yq8GftZIpus8-Cf_nP1ABX6cBr1CU^R<{-
W`z@zJ$eh^iyoh8Wr&DrX5@2|5H2Tiun3rCF{a+p9BrmOL^BtHZXpHJpb`aHbCQBA)YCyhs&!Jm0=(i3orbd+NrV%kvFk++U
gfyLWTjnv*SLv_=Hc>s3~E38%-
mT#_W<XLT*$V@z)5QmYKhMCx#1g2r$`k7NyJzqTOCBLc$~dt9bvcN)NgJG)OXH+*_;*&B`7TLJ)Dl?FbTNza?wGwmxv%@Z><
!_i$`QInCgURghwkm(){FznEwiVb~G1rUX{b9a`30Wq9S*ZQ3yop6)g_jN)powBG(6X_lJ+VdIytm&1W?=4w{pq2oI)yi2bX
@wO7TLJ8s-TvSU?eLH6%#6YR#THxwK#)4q@h>wH-ug5M^=imA7SzXWE-
6?icXxUV2dPzkkCxa?BADLSHwCP&Qs4}J?K8#WTF@A7$^Ov&*fYCe`Yz+5w%{A5N=h_0(G-
yh=sAtCz&es2I%<{V+G`v+}{5hm$A(@#F7TPoOUfGtA9z^_Nh?h7E(v@Q}>-rpj$eTyQwaMu%KYs3EJj(n-
JHhTC8`(wT{n?wuX*0k9G8=HkKG{iZ_WHBAfe=mvZdkd=XtD};8A0uyUq_K}Bk^Xcv%yQS5<&u#aAC*(N+u-
U3nC$thF#GH6O+f^b0FtASZf|nBg5`7-p$)8yCHPG$6!rAH=?3VY2iYo4zw5i^wErA625SlExLN-
+4_B+Z9@>RF9XI=9Yb$)|F}IE~{d+~MY}$G(TOvWN!5p(a;a<VY#IYuuMbKma$PmLHS&SK1u<Vp*7vvLvISJ;*46?rp1@LQh
Rjr4Hr1*NtI$AY!uE5{+gdBKoVn+{oALy6CEmwb{pK7-
%q>ArM=7Aqe5z>la>+zb^j9Yr1CE~`&(=6#2tgS+wp8eD+_6%GK#Ar_+?+Y93!t^<e*T}bII`QKvjYhSu&d|!dC5_6#ILk?6
+Zs6TJ@XEU=}i?uQC`=6=s6wyXxJ_XQscOGH+00w@@@#rNN<jjv7Jzp<l_3Hb`GY1s9K98R*WiNXWaipZ;p?!Rn3btPoF8eW
L-
^?Wl?fEH6^Gwde;rn@78}&TZ)dy*h7>&ll@cdJs)vzU1?kU)Vsjh^F$x4AOs8guX<|0Btf}#<=Pu<wa5cuzv`JxwoAmkan`i
xJ`$68Xml^_7r9#6joHU2mPiPozajumluVW0=1HHtU{w*P!SvSq+L!&}d*fb>bhWHFpW*FoH8T3!lVS2s`%6XY<)tpsj~8c7
Rx8-KF3YcN^1}c;({6TKZqWP^rvji*q3JawT9>AydGRHv{3FT*bugcyIjet2p+DyLtU%v9Tn0~`JQ3k3Jk6@-
)xBrMj{K~CPcFL$UY&?bfOl_Qf)90btmZ<iGMwd~WHja|iUl~=ruLhAN6Og}Zw?dxb6}{)b$qANBD_Z-
L|uB_8(|hts5pxrweF0qhxHQM0o38WB3!uiKJX0+%s<xjV7v2a<73Y{t0}^ACxe1xJ*SYUTsyS34GJ-
(#JOEh95q!Os_p4Tn?CjmrCTNbxwC!o0Lrq%jVYV-#~F6nAqP9pydA?M4zbMe+(UB>i-
y!8)L8dT90yv8w<~E}@JGQ31F>rqYakJ*7rSaHib0aet~RsEfM2;g>Xptsq;episbr?v<hIVNeaSXLac{R~SP7viGkt~D;UA
ROYJi-colc*u6_%dM5zeqK;{49oe`K`xY;N^q<lt7z!*x4}K^#YMQ+5*BRAipw%m>=0zr?>R>+*>PI}eiryp4(+YS9o&oH?n
F?3C$|^^C#6Z(*{2qB+QVnGPe$OxX!(VP)#K8Ijv)U5Hda26!hg$<V6Vy-
9m7CcPS{(t{c~snhq$>tgW@9px)B1D%ZNAB)rgrJ}`Qp^IN0S63?mV+=wFA1?-
^$X&Jq^^G*ESVE7~A%E$jC@pt3>8T?1a>dlr9q;W_T^WjC*kMN(4k3nzQ~`ogvFoRjxMV%OWa(htL%OqVyOLtwZK7F@;@`Ij
kfA~LSP@9BWmBRikV#KonMo<1!xm(Xu9$-foEk>Ms8~BUGbU{1aVo~GD2hf?ieG@5QH)0wC6iYq-kXXkc@MY;1yh{ovM2RYD
WS%uT*^@UJF6DearmPZOHR!ft5(!Nx?16pVV@9!UTr^n`$sxju^e9_4d_t*Qgdxw%;U=~jxLM#gp#m27Ugcc?mb0VV6;rWxu
TQlTvgPlYZ<<9^dRXi<2b3^G*jRb*;Jlh8KQMFTajcsXtfN%WLBPoV&i_GAfl@2{EneL-amQW-
~Qz_|4|Eqz#>iK$P%M89{yx^T0J#lEo7k%(nVRD29=+5=;<++(Yy=_O?PNm@>}^rM3TDEklaKr1P_FLO;@3m=m&rBr6PV>tq
{gzG+i>wSw^C%H;q$S(caVyX$&CIEe{0o25CG9<t0!dM=jc!OVOxKq>yb<pHP&eV~$_lEMk}u2~tU<CdzAu#e1^#=!z<`5za
W4`0I5n)>#7s_!_OegeVK>lXR~7rIRVtxFA)ZwO-
A~{(K(YvNJj`|DUOl2#ZAmn_N!~Ql03)Nci=WyQLJ}F$bZY`rc~YQzElBpynoVxLP;s=SS}^2lbX*HPGGC3~4eJyF-
2DLp38+%8Ou5LMkJv_Rb=U95nFABUgaR7N=lxF-ZLoOfTSR)M!fmeH9%~NY0A+bh;)WuX;~`VHJBrQK(05DAXwuUDz|^eSOa
;vxtu6N<&^OdAx2{&JrHB4N7vZt*86$z3DL9oANxKEJVc<@{vYcU2WFvDINGz_etFm9zqZFS+y(6k`Z-
6!>Y_M*0FBp982h_ceGhYur<S|zxkcV(1S0e92CNohU-S+ff8BbqekFfi_03dWI)mJcCLMGC)gP7K%Es^-
BG(P;QiRu3bBgW!cx#6!P$9?8AM4?N=8~5vbspF;m`Fgh0$J@HTE&nG+D=+3HmD2F)IJDWYoLe?(>80i*LU@fZw|8KlL_})3
PH?g5{LwA~frA4ubHF@<>!vTJ>_N2tYx(hTXk3gMpT7_?)bKBe^T(&d`djqu!E;I<;=bi^Ek7SF9lYQLl;4f>rS?11ZZD$YB
}zp2()h4Z1*tVWfb0s*kYQwC2oe>Y+w!Mha3`zA6xXd%2Pp48zpd8T(!pF}r08y0p8nOl8|P7!@{-
sR&i8WTFI*002G(5u+*=fzei!owSk75u$UbJN{|~iliy`*{T_Uw>RND@aBPd(m_GdN~b}uoZ+ykDh;b>rC1G#h1M?nmHVV~!
;{T|?BE+)*VZkb=YwS^dl>(k-
MM?~NW}bP&j%{cC4$KHysr|>wu9YN(2^u{9f#M~EWAKeotXRaLf@{*v+DKjY)ECbNEM)`<kjCVKP@pWvSgBiVrIFCZPt&8;X
+UADDrN?>zgOuFH6;+){lj6BS9c<+TO9~So_j>KC8F9ue_$Zoa{A^S{jk{e2ymaE0-
Dpb?5^CYWuSMhq~o|RI6Xg;+HVvhs8}wS^4KiJubz%=khOdc=CGIaeA6VUf(qxwXR;tuh`&E<`5UGhw?zFx}pV-
d|Btvcv*)HOJV`2?)jb02-h_xXHw>cTUe-Gy-
>Rc+l_{J;nobH0)BDqrg|1*1GnZakmh^r>=#xYCytdG#f=X>gqz%WyeRSd25eEd2-
h9;&aYW64u}8rZI|x(D?*&+7CAp<4(0_sk)@^|zPgWenxz~G!|mG2yK`<8HBJZtQX-Vh+&a0szIkS%;3&R_aS6SQs<o$>t$f
*JfCe&aS8~N~OMplA@J@?#9?24ZnWiDXzOtMsWgBMNP}7dnQ*Ve5Q2X=nKLT)Z{mCahX~=4;dEoWT!Z=yuA%yeXiOe^2#wr)
3D%zyGEE(lCb0u>d&BJwjH6|y4?!3ivWESN<8pIaXY^pT1a)#)3Gpy#AS|{2fu?GhS;9d)JnLaI!f3>tfO70em0Q_mZNCDKr
^&M(rumG%(puhG=p4b+Q=N++qc)HAbo<G0!?-
J?#GAraon85n#!Nwt627c^)5G%Z$Vf*O)?|=T6_d)oytajMPw)f&Iuu4fZXSa`5?63X#oS|nm{(NxdukO6V?pLhZ7LGGJ@U@
_LpTLrLO%}e(HU)xtDaQP@cW|No&rxW@dw7rpFi&`>2kvqYx>&6I82gfZeni66-
`c~DJ>D_aw6lq4Q#UT^ai^<Fl>UQ2#<_!Yp|$=TtCZR4P&0duikx;NV5%q+Xuh6m9{VG)nB$ibKv^zFZq7=FC;jMJVRltz*W
8^8^>oXnZgDI!4m;AboFggJrbWXUN!Vhci-ang#nB>Pj}a1EM(^afU(X}Z4zPH0X-
p#F{>|^WkOXNcC8!W!Y@8IO4$7kOvM)<oanhcR`$f_si!(bA!FV`hMYZ#BwhA%~UHw%ZloOXi`a#JmqrFlm^Obz$?Gr8Od3!
YO!)!|uw!KL0A;pxvrjP|3QN$j|(~Ad~O?h>wUu*kjG8idN;n!$&)0K2k4A`ooA!8)Isr>O977p5iewDD$GGhvt3aWNKU#%@
Q@XNhw;Ms2eT4j|`O1n_$McHg_wSf7gqM&4W+C(=8g$1r#ZT*6<+A=HDVJ`nd1ty?-wLhEQ{t{-
>$#efIQI)}g*;9)h@9G%<w#XD#Por?y@<q-
OTibXlBFAQkXR6U>!ixxWnDGB?uU?ECr@qfy3pZK(D|Iv3KkMFCg{Uaat7yF93APDk+wRAg#Y&%rw~A9@U5Bly{{H<A99D7g
S%IX^t7_HPycO4;kINjVDA~;#yIjOY5>BiKDP?vh)wWpW!!=CujdHgvCaNc5WU;W~tshUlHEd^gv7XuF7wgKW-igv{&towNX
^;kcF&y;BCSc{qK%vyit)j;}lT>^j>F}fP?70jlP9tp!fW$Od1<$vbyp<cj<s!V;!_}^Fs=Es~jO76envks|#1MpRAdEFdvb
9IHJ{mjRtWbScenFQXh$u4thn%h#M0b`cgjmsjl!kRxF|2%E$jf8w5bIVwP^o0t2+jSHu_@NGT?PK7>n*E;qQ_h!``IPc3mK
?Zl*3k>?BR-BERIbyZq+aVaO)Vx$BSjG(389#<$2haYt&rYdORq6WTyA1LwV#N(p_U*e?Jl{1bg;syDUH2PLzrkbtJ<%gZyP
lz#uX9dfmNE6ZT-&_fX$8R_|%G(lS)K4#V7)Fjfw)pmP!oyvl1A$tqe-$7aDx2lHVSi>Se#cds-
1;eY=7Sl*96wdT0ge_8UB0K8ScWG5ruy~f3dwl@&_f4P;xnTOI{o`^VZ^sdrUo0R3@<2V<ki+=($pSGq<fBF93;vMTT+b+o@
So9j;9r2||H<Z_@TpaWtJUQjBjFT@g<D^_N(c>qld|3{=0`AKB_{)?2vOMWm?jE20|MsN+#F=8dde5bNU!rLHZqKHae8A!{-
;UVlyV>+3p+yfFKK?r)U+m+P`+ZBADmbaVS-^L2?2lB%(-L_RW>Um1b$Tq$1B3TodWThfVf*H{Y?VZj^I@-
@u~lVCwTdt2{SFLd&Y7j|U$xmTQPpdkxuy#oZ8_79VoTc=tlMUmi;4s8WsXzEsWU8<1+kyM=(4>r9$np`FmQ^`vURnVEKw)I
K~l9E!YVmM^;2>!%8O=A!^zsHPt{QCU^aSWdCay2hG$p-
5RVt3Uo86C`?m8f78=&DpqG*Mr<88e+EIo)g)5F+Xpj~@g(pAe2p+bYF^S(|MK$jm`84LG*%iLIi?}2I9*pcFR=@^JhUh{<x
Pfk>5K+%S^MQ5n@xf7>n#*K0UPuU_)B6W)U=qv+rR~QY1uyv1BWU>`zJ1&RD^pCFY{(O08oRAJ&^(y5D~CVypqx?}%3w<&EM
$A$l3=<iCM8%-
Vze_{w>w)Pw=mo4Pd=FC)}&6fn)>1eV1U=l4#U4i(ys78+9E#QEJZBRV?`|~T*!3xr8{+1itg=pSXgQEu#@Hux1=F00+#yTP
g830V_D17Mm1X!jlDK#ld26WQITgaD<Rdq?iM;?S(2&l;jGnL3DO%@Gd_hkXoFCFMqRgN?8?WhzE##Isx#K;xXNnD+LU`o3|
^Dt!lB!oWkt6OdNBix`KRQmM_%nW&5gE`p1I_jYbbG;aAl1Z@Bx1Pm`M$himkpqE|%hLaFs69?cNn*GAX0sdC;h6^e2VorKk
bm$xdFQ&IIGEwt#UJNr9nzV1vSMG>M<W)!5l#-
lCyA4`D>uDi?USS8Y$91u!yt53zqcUiq=V0M9Z`nyrU=t40*yOCL%5@#yXFB!4Icw=<)k&j&;S0=z2menf|JV3cWL2tn9*Rm
~?vmn9O{x2zstia@%MJjEBgf>gGZPx?hy{)OHRhzI*8iK6f+AbY%4DtqOq(4S+H*ueDJ9+_Zz9KSycOd7~=3byi{!%G{zw8>
+kOfqnGg15lqmskCQQjG<VQ1!jpJo48~{9CIWL$_F@c^!GmKO?)%-
8JtU@34y=6uU0M4s%_}q8hk2SEKW4(O~tFZf)Vp8W8VZ(J@753Ea^}vYAYRBx%T=XNiJTE|g5gq3g8(#QrtgVY8}Javy)alB
K?qHCar@mxH`7;XYi$-=+Q(<0p3^gYrUO2$|WtNwfg*m@0Np31C1UBZX)-
z{p7jR#KND!^oFW<MMnkI1v_}`TU<j{G>C&RL5j+%(kBl-
X8soXMhe!;Z~@C`1Be9<M63!J6LqCm>30oLT83K_epbJtR;3Z;|5g~On9OBF1A`bnr)}OqHWc-rn=BfZ!_2m=6SC}Ei%c4=D
5%lJLRgR8Q$Fl+s$wBqQVq8e!!oyu%I}6n2b^9GPp#q)Z{ke=J86Y5Fo`&BUL%g>N2(1z(=%yyV$<n?cVo=c2B)`&~9a@iy(
=iPrak*)LTSY2QygnQj9ppc;PG6CfJh>sMO6TG^FP<>i9n`CXIL^qb~oGYHmD-QP=)L0Vz*k)TMvbrTYTO{_@f0w>J0W^+!H
%%R?4zum1k@htsp4PV4#&3Kfo#-
KY@X{yY~e3;_{#mV#5cs`S{k;0Jy9+Gi&cInaT|Be&2{kpV9$7V;y3Kn)L(q17+?M4BNe**uz`Y}2TOn;7$`d?hZ(xR|Gh@0
#@I`kh%hB@7&QC!$pw)mfjpkJ=Nqn-zaRLkh;%loSgI@Mpmo^;4!y*UeAC9oh-bzt74cJbB`WKhTVD1=#vD(Ai31V&C{34F}
>gg8C&S+66S*|26Y%dD|P^t@y7kVmBz8fm=VuR|Hgl`IwEt<F~Pmdl<q4UK+CaJ+FBW|9=41Z?I5MN|kpnk@rxyj#3_kaV1Z
0K?Z++bM*dl#5{j_J3>t!<!9#B(Zqxg*0uC&c$$pi>8aR$6cS;0fH?^|7C`{{(vA{c*K$`L)xud6Hndz1b7_DQ>3S(*^)e&3
vW}%XtDmR-1cPEpp^=ABdZFi8-
Sfzq?%yked7uD^x#{0aLwTs1>cLiwRZ|mka*MvDX2CLITixyabH2~*bXipy{Qa<_?6J9#6j5|KzLUY_@M6I7)&b++q#$&b&T
9iZdV6&7E`^f2c&1wBR5N2NF4NA_a5l5_fp>%XA9g{@1&m)URX<yx<0v&eKc61G8y>Uy2fuf8arU;+E{wIzd&}oass+AFjoV
K_uo`O^nzo9!?#)PryTq1$S!|MlmDuuGep0>!URkwdiJ_IHr(8H~PG*_7T31O&8#8(}^4hhTFL<I%v17uRjdoqyDs_rmWurC
q3)6hBn{uq^k;URek#3b>Tl4<dZXRUuG(s7fPH-
K&k^a<H79K@C>vPwGGUM*w$e8*=j=8IwVVoUL%#LnVbqkxBy8eBh)K~;0*|Yw=tOE)mbCcG;&s9Njho&Wfj!orIg7VCb*q;;
{UWj!GXK_Jey_SCkyTs2?6{|q0vy#!oIWex#BKk$*Cz7|=D*(@<oCKM9CTL+0Hu(@i{?fn?U;@}90{HX|?p@T!20F#>*Q%xF
b&t}K2yW~>EBJwuKHt(A-Ip^~)(ddTHX%qA9yu<frMo-&B%~?R&il$|oS61<M*~=OcUjr^*)LB1-
<Uozn`N!v_J(XryIEj;s)_)$|FyhJ`In~p(lwQI(eRg+`l7WI%;Z0khO!0Mj8Uv<^+Y|tXp7b`h02_W;sA{j1@x5H=8bzi?S
?W_L-LJ9n}$#?EoDgKFw=s;xW|-{Q2wh0k8-
ss<It^&3jbj6$<XeIo{U4r?F#}F#oV$+B6dib2|AV{h=EX6j%C&uiYtzlvKa62zYmRakr)D<CEmi3Hn|GoFq*<PHNQC2Gbc|
6Kgy?k&KoI14nN?(J~r9<F<O)1efy;R?5CEcd;*z9(sNWTBT`5{P$?uI9iw5_yHb9sZbwbyS|!?&35BA~jIy+}HY=^X+=}bi
Um_a3$Y)RUC@)tkS}nz{D>hB3rKL?xR}OXe+51s?+)iJ9r+0p7xeCou+Uug2Y~r+vfGyZ$ry>!Sf)+~97-q!?j-
^NJ?)n|QTFLStDFF1S*H+!vDwP6pj{W&$GsiW?L@6E9m7m~M!qS6f79W7WFhPNu8Wb@WX$;M#ColZ_%zGiCe(*>pS%4z)t~R
ro^s*2m7F_ON!d{$_s)O){dg;%37_QG=OPWPG7236{C^@$QCukCft2K`{6T!I6I=UoB$D`pHo-
LjXJpOxM4+N6pV%h7-cCpD$wy4zjmjwTm8e^$18zy5sz{0}H0G6MYx%5X?L8s(O(d+*p*n!U1SAFkAhlp5w>RsMoabWWyUq-
FCd2yAJ`XdS^N=cA@h#?Xwvsl(-o0y#gg+D|sdU-`<XgwhsqC|PRDtHB<ndg7@!#RqJgRoS%ay4B){pP5?W#vzIH85ANf-
^;Z=zOZ$4NSfDbFXtadr0aPQfrFYNX+AF7LLdtq{VuPY?P=19YUOilxY%d2|UxJ*ioxYlVtprAX@mivY+r1FF4P91mczJPN!
2`N7MVIX4@r>_|w0IH7xT2l7jOOi5qcR^fCvuPU1t`V+AcmDNAJz;M+wCr{G{^u`GgQdS0ZrPnn!d<ZJeND$I9nI_jl#J1-
2iY%`Bf-1gC250u4r(DLGIzV{b}GlgsN%zJKbQFb%nWeNc9z{VYnKMOAgRgaE7c*Ik2kksV=6Ry3ufl7~f(vP*;{{d15mNE
"""


if __name__ == '__main__':
    if len(sys.argv) != 2 or sys.argv[1] not in {'check', 'install', 'rollback'}:
        sys.exit('用法: /usr/bin/python3 -B - {check|install|rollback}')
    try:
        run(sys.argv[1])
    except (DeployError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f'操作未完成: {error}')
