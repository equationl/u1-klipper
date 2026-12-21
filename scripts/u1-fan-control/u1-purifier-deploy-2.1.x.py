#!/usr/bin/env python3
"""Deploy the U1 purifier override through the stock Root/SSH entry point."""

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
OVERLAY_FLAG = Path('/oem/.debug')
BACKUP = Path('/userdata/u1-purifier-override/stock-purifier.py')
STOCK_SHA = '2a23fddf13672da25b8c80333f7b3176fa898643bf841d2d9c4503199c1bd7cc'
PREVIOUS_PATCH_SHA = 'd576328bc4c38e70852eb291e213121b724524b2b0d510960319a777c8d77676'
PATCH_SHA = 'a809a4d1b1fb7072536fb17d9d47c6924b50d4d2c3827a71723f2b75ef89fdd8'
IDLE_STATES = {'standby', 'complete', 'cancelled', 'error'}
OPENER = build_opener(ProxyHandler({}))


class DeployError(Exception):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inspect_module():
    version = VERSION.read_text().strip()
    print(f'机身固件版本: {version}', flush=True)
    if version not in {'2.1.0', '2.1.2'} or not os.access(SERVICE, os.X_OK):
        raise DeployError('这套安装包支持原厂 V2.1.0 或 V2.1.2 的服务布局。')
    if (TARGET.is_symlink() or TARGET.with_suffix('.so').exists()
            or any(TARGET.parent.glob('purifier.*.so'))):
        raise DeployError('当前顶盖模块的加载路径需要单独核对。')
    data = TARGET.read_bytes()
    checksum = digest(data)
    print(f'当前模块 SHA-256: {checksum}', flush=True)
    if checksum not in {STOCK_SHA, PREVIOUS_PATCH_SHA, PATCH_SHA}:
        raise DeployError('模块与已核对的原厂文件或任一版补丁不匹配。')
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
        if checksum == PATCH_SHA:
            print('补丁文件已写入。')
            print('Klipper 当前状态:', klipper_state())
        else:
            ensure_idle()
            if checksum == PREVIOUS_PATCH_SHA:
                stock_backup()
                print('已识别旧版补丁，原厂备份校验通过。')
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
            if checksum == STOCK_SHA:
                save_backup(old_data)
            else:
                stock_backup()
        replace_and_restart(data, checksum, rollback)
    print('回滚成功，Klipper 已就绪。' if rollback else
          '安装成功，Klipper 已就绪。', flush=True)


PATCH_DATA = b"""
c-rkf|8g5QbN}-x&h(@tV~U}i&uxZddPbG#n2jxIBsu;vj)!w1kJ7~?kG&(Ms2cs-
2k4XZ8Tu%FlI{YyJN#JS?no+$znXv86oFkV7K_~luvmoiWfZTxS#)(3F0R^Ml(fCobsYE;__H>Rqq*1dLSAXPo+ZI(9IY3tA
g<M39~_U)FAgpSql@=v$D@;DulUpVx(3|q*Ja@LHMrsNk0n6+-
t$`RsrN3L1l}Z=hKq0&MvJ8O?&N4N8XmnJc;!DpyZ6)^PG*5OM|^u;6o<eyf96fsi!mbhXW{COBR@Pjc{@6MbMWq82WO>_?*
sC~D4KcWYkz(j#AzeJ@7Ml1S$R``;XU(K!F(CS{%Rd#hgJb=7Ji@HE&O>nX0^uAViiX-PRHrl;LYIRqAV%EFrec!4z2@#m68
xH7C;Xt0RKHZeFsIrOJKm_N~7x52Ofj$u-4z4TvT8JwEjJ`{w7-KOmI_Bs~rtqAH08iF*-f@FgP0>U5w5T-
krV$Ng2KyIL5Qn{lN-
)c=G=E!V3B~6YgwqdUAGA*yQ&wx+d(!o3p|Bo0GRkPVwvf@I&6!4<~0ovBpO4Pmgd`4394cXFngjrTLmSI{5pWgZJkbBb-
l1gSQ92I7kMu{2_-
N9v=g_W#CfC+UekIcycs6WHa~uIS9kx@Fy3k9JIsL1Pt?tH(i23Tzb2;gP(sKT@2oxih(>YCwTkV&GX^e;AnJsHoO=f9=sjB
8y<5^M?;&Y;j|w8a(wU(I*By%F&!Qso(<j&tP;e>bDw}b8kB+Tz92vkj{Xe?)+q=t0JbKS6AlHA;mP}pf+69&{Tqiw)q8MwG
5q=9VtB$7`1#<XK<TG&Ik6xRXBSRB0kO4QeU&Gci(U$eg9ufJN29ah`GAe5o3phVuYUUeZ1{R81peZe(*YEJYzTGSXnPH&lp
3Ev$kUpKC&#ac(8=LjtlU_x<8T@Vap$)rS~T)muU3be_cd%i#XXt?GyiV13g<zi=eehCn?o{EXgF%pDp0pk{5b`J?zd|X+_p
36#~F@XdEN!SjAwq5c&DOQul>b^KfaFUV20uz!w4qU8;#J)jz-NSm`&T>5)?F)!<TRY|19BK;?I|}fHeufM6((D+TtkigOHu
kG!FiK9W2HH5TLjoo!6q|?vVe`R2#A2*U$qgh<FK}OiKDyuo@*RFk^`zKDY@MD+KNzM+=$4csU1P{4x6}oEmh8iMIe-hShS=
99*m3!RFJy?wT#n`xex8$NMfPIB!1yTf6Y?8-NLh4gP%~hQ~H2HAC>hWtfInL;)Dv5i->*nft$wmeFkx_xC$Q@#k>-
8JQWc829_2?1);?bUL~WX3;H_Q)JzZ#Xv%NcfU(ix%T79tse)Y<?X!x+6OTqDkazJ)g-
!IjFM##Oz5^&Aj{ZQHq_SgW!!&mE0pAp<_SlU3M6)^yZ?fyr%weT-XJo3oS3ADADfz7gX=y9uP7BSQHw!{B7jgqKx{zpV4!d
O**aj;-BJO`=H+UIOctOp`>s~e<N+#bzo^wS!GMa{_q^4o-
Z{*Gr3ZuVMVG&U8=Ms_VGI+!`?Dzeyk3rY)n)^$G&IJ|$7}2((+N=ANw5JF2&jHL2YoN50u3grW9KJp@PxrDZ+1J*y18&S^R
I11pq=oXb!^O_sWvj6{|_XqqtezUK&#a<S-Hw|x!P#{JE8H?Nn=-
aCJxemH09xHXLyOpVfm!fvu(`9wl?ots=^1Rvc_fY&b6z;^R%i44TB_xfLjdqT|xys;<M_dCfAxl;4MlMPyFH<RF3#tZ3?y|
3KKMFIO4J~7EIA8O(#FYrgn{2HT%@>QwoIYnWQi75?C#!IzU!g9azvsD_GQxWt}Eff7bV8za*dWS+8XB*<f{o1b+8d!DN)zY
D!33G!|q#q57UF1jzhUxWgId`HP7<__><IB1$bPtiwu8oK=*T1{Kf0?2*N<yv~bOOC5@*-
r0J=md~)XpRQ*!kI9BN1zhlLjI(m$xhT@L5XwkX7Aj2?6<~?M&-(7(7q+8GBx$Ac`UU2W{jYg}*`%?k1r>>=QPTc9^-
5+YOSqr1L%=GGCgFIMEgaHMgOLsXAVFfTNgoWCRZ`D(J)XDQSuZCrrJ5RSN1{KcT(UH2_j63T&uU#oaKC3mzi3mBpqeYiNq}
yV0Lj8%&i&7@+{)`U>&qZcLeNEvRb6Xa)LQzhYxIDU4u0$W7J(Va5wtyO<w;`-
7t_e(fj==Rn}#znwh|HL4Ke+(tbJRO8#2BQ#-
9Zn4H1=k@zGefegXyCCEShzAiml+pi=H|Dc_nuIwfs8FC=E9TLCbCwRNjhLO5jkL}+H)2_W0xzOogpeSQn?R+&pAiW<2HRN$
r{SQ2nn2~fbg$n!6w8(jS`mlc!~ES6NP=32puTdN8!;6fAKB}ClS5X-
9yE6S`ALnh&}(wn>QF1&dyh8UN#87owL@)AJ7co{{rz+dDz<(hz%t$$Tqs^{;bPpyeGmg#%80-
yyaEheQW_1P6zn0z|;5+&z(M$JBfMe_Guebnn}5=oJlE*lEbvYJeF0Fiu%ad~e+PEBTMWz@9p$T&Xs%^JriUr<y6(<WXu;B1
Oj1Cy4?mEh!AQVmj_6V+g=uVIySY;`Dk&AUOH+WMH=q3qyIvqIdO7TX|RZwm{QBdB0`IM8F*9gca2R)-
_pwawvJcWH4r#$DJOj%laXhNIlj*2uuyTN(-
5?(B?A;s#bmo~&PO%vT%p7qc;3jRy<=au(nTo_<h=#UoxU=DuQah;mss=*5P10E=ayaBpW*BpHVWlkh5B`Lj{9#=~MAqE!N`
?M%U79S;Q37%~Y~R&IzggB3CzIlOM))$&rT%8?m-@+aerKcZTz2#<gVP$7^_R{)T-;-
+GJs<bxtXR}Lx{JH6h{t?@t3V@x*7;TqaM>En^64e?+ce3aht(hEr5?n^>#W=7u#|)vXHnjRZWfpDCu%mhw`C;id2rP3Cm<w
TLPP#?APi)~T8}{9reVc@BN@685^3dkhmIpCoHe&r;BMz=`lP~6_O)K1JeAyxis*2lyA~0tgVIvVoR{_5TmS|-
e#9=fEVIJV-UWFzyK(SlQ;Pr!R(NQK1xV1crvdw>{vt&gn+#VKCs7bFV8nIZzzL&*@s?{bz62`$~Bq9?>81rZf_&5$%Ax!#$
YQgW&;RRH~;!zSTlE^q-wbW5}S<EVweIrrX7h-
F$(hHyQaaxyRJ5$Je3g1KB)T5Rzn48dI8(ui1IR*M&Hj|>%`=u17S_63D4nU;*X4VqwfOt6vU9g_5TuReY5f?{v0Halls+dH
q6D2y5VndHnp-!tTDKw(0G(Y4B-X(~6$ODUG&>^U&Z~Qn!w<J-
~`!`o&XqgpGO!nwCfG>J{rj;QgrkRn?O+vUB$H6>cmc<x)M|HHB_7Kfn2)cz7OoB=jWYtLuvQSS41*z6a^$PHcGjtM8rz8<h
h{m=DIe3)g3X_#q@m=F2Dw>6hs}ZRE@P@gwxbFeZ6*-Y@m4TDiAk-
3#=VQYcmQIl>1d@ocMz%VLTJku1$vVPn!KvTe5UB5*0kb(R7D`Z9pgf$6;xGxg^>Wcc)R%}LVsEV!$dgChU@+AQQ3<zJa-
{jr5i$N1`0S`I#=I(rP37QEenUm>BBKz9)GJyXxRoTP6~tX1)ZHIH>FOO!!WAFY)HrBPiXuFC^+T**Ev~&PzT9!+4w4<KIts
FXXB%KQUcI8=XqozjL|Dhm3K9H14wg*4&HV*1JFdWsNx*#tNrFnKmBMM4;!V*JRWvzb-hc3WFkZ8sSbdk9Q8FR>hp2g9;sEc
O+2kiPYC?2fb@}=b*AEHVCh&U=m@?-GYu!I+ON=l{*O`9uIbBl0QUh!e8U}tmLN;FjnO^H6VdeELLfe-pk_&e=HkLN*CwJsa
oz>C9PuP$7%4{6Xfm@Si18i&-w$Kp!9OL<9B>!F#)sGfbKUPO2w?0DN*hpiAC6RtO7-o0ZnB|g@8imTP+--
1q4NUg@WtjbXdtDHLB!J{7q}%J9u3#})MrZ@;VhVnj3PnBLZ@LD$XF)cL({g>)oVK5%#$YW09XIQrXW?>r*F(E-
r{iWnwl>0-ZgcA>)88v%Wy98Ew<QwP8q6`<5$+|-Ozdm2o(DblM}`=FWHDx3!LnVVZIF-
s#W<K5BglRg3gEZsvRVrbN%8fPRkUpAT!G(qgdBKoVn+{o7w8wkEmwb{ooc5lq>As1XMrC}5z>la>+zb^j9a>&CE~`&-
7IMvtgS*FpL}Q)dj>8AV$`R%_k|61VY&(974j{ajQw~*qfxD^Gqf_VNuzQw&a%_kwg!%S&%AwNcvD4CbgyeS^c)X<Hf)yzsj
*$V9XeuXc{_w<q&LUN*iNWPa&rAyD+g0RRINo4D|(gBGwy$)H^+O}s^-O+yU!F|vaTk{vM4#7niA9-
t?P#94{N`uE=9*<tRYJ7$^IqQo{zY;uC%Ou>Yd@}d7=%L5P}8$SKT#WlAxTra_x<_THFI+U-
g?zwnN0ca#pqIJQ6SS(CA*;4|26@H)b0bu|z@u?G*uVqGYP{I#2rK0jr8Q4W_rA*S_o*pBwjTq^o7c`3z5QtC7*)oD7q9+Aj
teP=m){PR1!saLtq-!sJVP+@WrETW-+&NTvdyP>AWFBHD_kqk8d?ru-
4fe>!+Op;`Z!0)NU6O@X{wxCov+c~Uo9H3hf=;)RLV#8(_-
kn0Qk*|g(Q)dJ7P68|PJ6u>IJQ)v<Ykzj0>mTV)C;0YB;(4%D0aIUS#v<{#SZx!Lfh4+!W;4l)HwSuibCyh@%>vAeZSZ?o2a
IEKCovB>gx7G~`F{Q-
0oh$4$mHw#h>1l~R^$M4jD)G;q^@}@DmK|<P*`Pm8x65`p*m~sc7#^{UWxD6?nyXthqz<7*bFbq#&@M5%u0;#}C^(@bc8y{U
l>zl)S1m<RHZs}OMpo(YD|bV^(s%2qTYk?}GSmCgw#KY&$u>f9;5KGh385)7e1+EG|0%E45HS7zHNAIKm|QJKIK|9=vpd7X&
S>x1T+PS0Wm@f~soPx(;y8*Ge~k@A=Cn<Hpl$MN{Oh7Fui4p-j}*de<eX5`Vpt-nNquCeOphIB3=Vz|la=nO>WL_fI4WgXuL
Vx2WmDqzo^>Kp?HJ&lJn2BIX7?uTt(f#`ph^pBY@klxE3b>`C3KXp$UD|#)cQySzbiQ#_6uG7^0>NMk`tp7Lil*P8%6H28K^
H6SxyeRrw;i`Cq-$wvq?`Csh4wtmTq`w`^HLF1jF__x^M_F+^4SCmx|6lmc%7%=_R}H)ZM2W+q5Yus@o=-
<tYAR)7%&uWQRF#<ZLY^vfh~V<hh5G1Tkzv*65rtctugeXc!f1<K~?JTLPGhkr|4j(UjsBpk@@~QANq*Id^xaVoIKL?Lfg4-
{jbldZ~0}#HL)zQ2Pg~7S(b1vlUBD%@?ay)KIZn;g(^a5Q1K9H*5Px+FG$}Um^|YQ2ttTEnLj)%MG?Ji`ImausSB?cB}3k#S
maTNWQqDuZy|zgi%KoeB$U~z#B#?QmbjEz$LP&n`mW-
*3E21lIgI_G6a+N&KwjQ=K}>XLrrHn2CsPk<aK}lm)HEGro4bjnnp?`M)EiOWam6RH6|-
$hxyXsQJV&pA1&zVQH9a03<^zmXjt-
d=R!o1y3vqaM=k^pgndnCp>&lEe(<F<by_wI#$z;HGRxVWJ5z5OyRxFbsTtBJH=<b{>fjC1hzH6`pn_^zv@@5YQJqL3+ad#>
NVvuvzq*;GFC!A9lDK>)&lwic$mXLfZpKD9<5=RaR<W384Gd9hwDKgGEM!g6xoSx#Q>bylWpq}1IUD)2S#-
<x=)nBnP>22&iv%{go*JY&(SUKK)lcpgQvAXUgm&V4%T-
T_Jzj&F8^_^t)vTW$ygwh*TXJ4JcTF>B$C&I6^_6$kjKwG~f;kDPjHKE-i=A=Mz+-D%As8F%g30L)^-
VB6MWvC2DE0SMbo|O~maeALH34~EcM1&iv>S>--
Eu>rPLb%so+0n+YetzxbhJ_$)M2@)>UQNU0Z^NuB*)siyYF6`4zsl>zp0XiZFoXH(s-
iF^@=?f13z`C;Dv%nuV>YcEKA0W2@R_<!<fgqnR85`r{2MO6~WRB<Jx9-9zzelkg`z-
LmI9ci3dt#fzS4Udo2!Y)JyS2+uOPJwe4VIxC6CUY;{NNx`4N1S1ZIUW)n+6g9K;$F=m(`K`9waXvpe3xq_eT8w#U6^JwhjU
CLw?ugB=COh%~uN0L$RcDv8_x-
Y)}eh<EN*+2C*lGCyyO@hUQN82~+a+JOBjq+GaR9f|N!S+Bwxr*JLR)da~tN5JE?IO7=<@V5ut)pI(h^w?N#)|_o4Ogt-
f}fuCn}uUywtndzCy>MLoO|NFI4;lyA`FxS%oDwb&8GEMsHPrjv}U9rh2^UP(YGh$XhAnjeVwuIRS~mWwy;9G3(HitZGll?;
h2h0wOk!a@CX3lV+S#+ViEdlMcGL!*&HGImT<>kE<uqr<u+S21Mv1boCV%25RVopC|c<-
=(!;rHdUoz87&p7A+gZfWWREo^zG+lJtrIZ&epVbiRbxX8Om<Pzh-Cd-YOC?KiLC$%7cI)ay{>x1n-
l<YAR?+61s}Rt1A{>Ao42A{CKV}*W^+4`gS&?vRb4H&{Oj2?-
!pJc=4}f7`|d=xruGo4~gzVORFgIuEVSAC*H3M)u7f7g>NH4AaB~<p=eku={%p-
Ti!QbQ=LxstUfJ`$a+3TWBDCNjet6|0RXjKS^j<9@;|E8FJ<vdnDPDMDy6Lab0g!FV%>B37q?XMjLmVnn?oMoH67WUUdivY;
3sp43+6+4pj2Jaf=9j`vv0f|!@4E0095zvPG^Mc7?U$8^TI7GRF7V$)r0LsL%iW?hEM^&ICfJ#i@t$d^A<?+J+}7?vyKzTl4
;_?2cLRPu05W1cXbW6D4d6@j(X<TEEk8vKYiPwd;U%ir@2LrPnnH*0Z-h+(l=k-
TRP2Bj)dWMZRFiKmx>xEga9cKO6Kh`Ie)ylXQJRJK8JA$y^N~0qnNFH+GKzRGHX+EPHRhmNA|Q#i*z2zBz2jlAxmFbc9gOOG
i|78$LXmz#3z>hS@<6TxVZlKGww8G*~2{WdZuBVtZ);;x$i{YsB^|D7hT4)Nq1Q?$}Q$f-
rh4e*X{X+oCLaW=9MF}=ysn$Y++WSN<%B(f!u6_)mxO-fwoBO-rgR#*TP(;k7whrmih<D-
FzN^KaB?|fI7IkLrn}8fThawS02d|+l2AF1GWxNr&-
VQXSe=cBE8UMg**!rm|s0uIE0J9kG+p#hPN|ppS=J5&;Rm13ZIr`$NJRvUVH;qDT!w6^wEm_wLhCN^el^=53c;>owwiphUJs
Oer6lK78LIjnDVZ{!k5P;Krl}>n7?NZF0_9Wg*LqVdr1J}gqwQcF882``O=TEEy?FcBwYQiJZ#wG4P(|en|L;L<DzbNy7D0D
9|SV?9h?)b_1BoC%ua`z*>mKav?BpiMVUbJeNc1TABn{~ei;Fj<#OE3S?chlA6+ZFT~*mNci)A2y5Ur}I2IX)9oMs*Jt@?tM
cuiOu*E_b2~{+Wqj^3bBP6zr-pO&lo<*P?VDjeDm_)+;o856C3DQtXP$9tBI4Qb1D2v9+zAS0Qm-cMjFOn8noY{s5#={vis-
5?<RdB=5)n3(3IdLhZ@0HA>*(<d(U&%+_{Gug2ZjZ)&7;Q<yHW#TKTrp+u1!Mt76tR2q@Ztt$Q=T1aX>Hd`1|!8O{1&ZlI+O
N_0b5lxWQ@c&l^?%j;h-&OR|yL()2DEuplavi)!I-
4zuc(?o^I!_RaOb5v<r2;C>za<CNLjV6qF24n`maQFokogtsf9pn`VVN%;jIGzyx%!_E*!}U&3fQdG22(sxsI!TWYcGUHt}t
Ei#2=wkYhje2{a%<~Ht%$gvsXA!hWM@E`&mCj7tc)r*ni(D!+5;U<f}Qa6+RS@*svL`7*{MdK9@uuUl2c0ax>R(dbIReUAZw
b`2L?>}zCVHpQE3M92(RjWSdt+;l)UFO(D$xhbT;UZ3waBSU3DYG)Ew!|tQu3?gIBy?plQ9ThOi>U)|{dnT7U^%mm^~?spSX
Vyvj+9n=9*aRpgEZKi*q}$&0ZXt23Z+(V7Cqjcq~h~Pn;(5=%Vjum9BD%UB&NYCxWC2Ztz7>t2jRsYu6B%5-
Ce+LEcQ^)glr`th9G1eVXP^VtsS!U(b(Z;h3d2N1G;=eM3M17Wp}+Gy0c8Gzl!#wG^{I6U*-
Kmo*rY1ShwndN+rWaXzrJcO|kCnD)28|uQlxzJy#Oh_b#bc$UwECJ8Z?5JzSBC#j%OTsTu|VZXCn-
c(IHXT9W6ZJPw<3jT%c^i+hF7sPrDSD~}vRx^0Z>A4g(^V9#D{o9Rc}iBi#`j>~Y)Ab(jBFi4EO&vtLqggsdGJ=C|2)q7ekw
G4G#hhgqY7%PWY(039HyvlnH$ue3@SXf(gDlfnt%!gSlq6T~3z0T~1|M~Ajc|HErddH>y>w;eiz*FUOwlm`0Yg~M2djqllmu
nfEc_`iFk%;3)?+P$kEf4R<sYuTI0nB__n=<|7+kcB^tcPs5B$Hs#Yk>EHPer<-JWn6$t*@6;zTP<bVsD(3yG-
=>ms7qhhg|`8-
TC<HNq<?M^ecCZ&;GGJ>A&zzv2DHQQob*d$b7qpK}tT+@R+Y7?DA!3`Weikr}`fMC5$ijdBxqnmP{p_)bjZA6&(AK%6MAhUW
9omVw*fY7UzM%doR8HD!#CN@mn@aqPX*6&z-
SRW=b`SFX#Oh3}nukCGTIg(JqnIYm>326C7<g(vD<Hn<lK=WR#1N1MXyuQ^u(yETsjp@4x7>y*8c|-
6An?iqEoiwWcgl2f{&8wH(4KIYs$XaxKb}X5s7cMt-V>ng_GdBhzEHEin9s6#(&g5&BJ@Z@uq3-(#X-
4GVf1X?sfQCaoT2$WyrD$b|-J;Zu0BFh}sP(TGX>7Bi}O-
^hnCPtC6I&7H&@`S)PlE@BC6FlC4?B!nC2CJGVt3^X5E1D_roxv9BKR^x?)02;l2&^ji;d{pXw%2DuyKRtq$kD~0;23VP5%4
9<x5YyOg)PUx}q)j>ep$BD`%1{Oy3SlAJ^O^+HO))9KauTDR;kw<~0J(+PR)6xrOt&UAqUF>VZ`=aBo^}}i7MFH~2htYt@n$
MwaXnV#lER5h-
@bHTU6rDHyB!u*+T8D?_l8?im*xSx`rc2k)a2W;mZyzswo5ej+@MV=H>gBKetTI7spfgN&=Jcnnd%<SN<Ebzy<zpnr|<@C5U
S6p>(-22d4JXSyZS_S#u^=0S?#hm<=zpU*W|dc>o#Xu(d~j>yaC4iQ*zfM&-R<%jkc4Xx#XH_C~=r@WsMo|5x#!Pq=vYPt-
h`;rs8dInNHNr-
W6jqDWl={pi$B2kLJo#Q3Jr8ojgaK3C3A%0plu?0z>z}28CrbiJ!ye$k||CqoF(xVMN#}2Y9!aZBHKsFfw`zv41;S`msL;&o
WM$t%rK6MkL@%A4&W9;O+1ze<%f)GZ(*{4u}K<cvRy3j1K3(NYla)g0S(dnoo!(OI%#vFnfF{0_jBZ6kqHLQdw3$=@%XO7kW
1!9_&vNMd4FG_IRyS_R3MAKgT4of$6gyGQspX{&*IcG?3vGZ00+=msWadlgC1tWZ-NEZ;sn9ulfb48Veqw>U+~!<gc3eTdN#
HH<+Y(9(l??Bb&|LHSarbzl$CeJ1)Wob6v@z8n`!Cqwm$C!RjO3+QgMLAfCOVV~WlaxTB3^Jst;1(vUsR5(%kXD4B{w*J}=l
{VTS@W?84?Hom@+rM{9io=-;SgS;)_K3u`?QhU~iQ)N(|=nEk;dpC~eARZIN?kNEb=wqZ1%?21bDZxtWQe+tUG-
{lm4hBcU!ZV-
$2E<R=BTRKn2FGms(ctaDFSrNjfD~?p3W!gy5iky)s<wqi=Zc9@zz1|{m~)>r=fzrL3o~v|Rl$T8n(tz(wWZm1+AG>tZEC6u
&GaUntze#a+SMYHTxgC9O|et1N}A#AO|aek7Eda?BF8uQQx+B^hYynx>Rbkw=$V?_M%>(9DHQ^wm}#Ucr&*n*79048_HP^8x
4qr_vC!_R=MLJb40RABG4!c-
FqwGs2=ibDE1rrG`xwuCCEEmh(gBsa`Gkh_d`2Dr(_+$yCo<~tpHy|@IgGmY3k9S+eNmVGs!QhulKthq%};Ia$>Wc_<Ccdk+
Ft$r@lVGmACBw#2?`aCk)5azWq+N66^4KaJ4?Z-
yQ*~GwcrQ6`&zLRi5%!a<B@A<sK|hq6bo5MAW*|YWN5WSA4oF<B^yVx$To~hxQQ{2N-
1$b#>G6{eAlEu*YC{ADPiEaIuW(nsLuM#ebk<?T`&0q8d5O6rleR%fIkgJsGl-rx@vw7?$Azf{@o~>@Z^pkexMrR3b6TUptG
gI#I~^<4F}>gg8C&S+5t3M|26YvdE2|VTk@|hVl^n6fm=VuR|Hgl`H=O&<EOEWd+5Rg9vZUvJ+FBW|33ih*O(|MrOLaP$a|<
;dntFqIFhHAAcMcZIe345!90I?IYJE{<!9#B(Zqxg*0uCwc$$pi@v&Hb6cS;0fH?^|7C`{{(vA{c*K%hb)xud6Hndz1b7_DQ
>3S++^)Ms1vW}@bt)Hg;1cPFiLL(2M^hD3oy62H2-M?2l^FRR-W7EHvy7Evr)q^b=tEML8%Psnnngz><Wp%gn&-
psH(`8v@@cVv8Sz~h}DWd3fd`E-x;n{%QTL+APlY-FMbzU3T!P|qgcPW(I#52`0r<xgKahZ0Wgwv^|4Llpnf7k{s7chRbRDE
xOj-%A@{BnHoZg|MXAN<~nvy-=tc44e#-
da9ZQZDdqa@>9ng5^lV(6nW|buUILoF%sO!(x*R%*2+D@{{r@@XD$sOAM_nJ>|k_b27`s)w)tT+L+O+k;kshe8LlHiX8*SY_
#jpR>@P`DjTh-ADHHA-IQZRk1Q5%igc?4+nVRccJm;MrxD7?bb@Q!jr6BBvhXPCS)1E#lo@CL#*L{zWt+RY8OG7^#OUZ&Rky
I2sq5e8ml}(JBzxAsmvulPWNy;>_qi%4ZqT#@(6Ff-
N>HA;5xbK@!wa!a;Vdp_r04RlV3+tls$vx=byhN(I48yxT13A{{6z8=dj;Tml#?JczX@6xgiSs~kiRtW6PN(@hyXr)gKHP{v
4KwU`?YGSdEKLQTm(1Po)!E+NuO`%jPA-AE9(U~Wt$MB3XdF@(bC;5eG<}?Y5RTUZ=9I+a!UhPb#+<U_}LFm{$Wg?7|pWQZ*
xPoq1`O7K2=44TK`(!rTnU?zI06`9W;E^QeU)|f|30Hq@irVH6s*jT0K$EFWRCtOrbIdqBuaKL;^kKwRz(lPdlN^)R25)(WW
8PLrWRb*vzzGFwQY$B$WSZ!J`~)$~bhZqQXBId@{5<q9@~!aruG(MKQOml87BrMuLu|2x1_VrDK^khT@20sZ7Ru{P&?zE)qk
av&36Cu1zk3IE*H+OwA7t^_!E&gP-MHKIe&)A%`FFuTM=je~j8>c;7B5Kl#wIq)#BPk@Or{%ZMu^AE_%OpB%km$Gg(~Qr(W4
#<fbcB@+ron;B_oX>C?odASwWp}#;hc#zMY=22d*RJ2-
(T~}<HQcF{tnywt`?vwWy>2^DP_?@2lrRgd(M`@>%V!V#iECRM*ldY0OSQ1(&L1TC;MsO_MVt427=+#Q52T1{-
MLoCbu4bteh;!)A#_Ji*F(yiBpDz6bj}jIhOtW|o{Dm<J)Wo2Ou}EWRHavOa-
)G(n5%q&xGRYhik$1VCPNkQH7_s1T2V?f)jFcUOKh#SX=V7=$do5`i=~QUPt|H~!8l0eU94=Qp+DruFHtXn;92{N@PjGMXXy
EbheLWCJii>5hC)>p)+u5S7#=j)^r{ow*ec3P>;RY5aRtB(qx6GwKvJ5&UXNsQx2f_AqzP{>vFFHiT;#2SZ8j}N?5BV}`#mS
2+mDHb+Fj2Y$>4z91kur<jnrsuJv#0Qf$VD&Ds0^(qL_?$~PiF<sAT;&-
8$X<(xHt$)g)3Ln_2cgj>KkVMbY}x|wJJDM)P~Nds?EUATZ?<0{pmweuW+@dn2p3ZzGmTw{6SjGm&kgFD$pUsSxA{C!Ir=?O
^O}4$}~yFuLRM;$Cdqr4?N*K^AU(wt~;GhaUM<Y*P3mWc)_3kEzDt=Cy*4Je@NVj)1;R<pmh)*+8#@2DN<P~V*q7mDV&0XrN
y!clIeMo-ach=GLf&@^Qkc3wdu&0((Sx3)UwSyK5^Seb3RZO+d<2VZ~59^B+eAB$usY{xkTB{fR{-CxCI-
xF#asO7*stv`rr{y#70t+|0i5~aRQZY@uY>d+W!IhOF%9
"""


if __name__ == '__main__':
    if len(sys.argv) != 2 or sys.argv[1] not in {'check', 'install', 'rollback'}:
        sys.exit('用法: /usr/bin/python3 -B - {check|install|rollback}')
    try:
        run(sys.argv[1])
    except (DeployError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f'操作未完成: {error}')
