Snapmaker U1 辅助风扇限速和顶盖手调优先
适用原厂固件 2.2.0.262_20261207151246

功能

• 辅助散热风扇为 cavity_fan，即 G-code 的 P2。自动指令的稳态功率最高为 50%，
  低于 50% 的自动设定和关扇指令照常执行。原厂的短暂起转脉冲仍可到 100%。
• 打印中在触屏手调后，本次打印以手调值为准，允许设为 0% 到 100%。普通
  切片指令、换头和宏恢复风扇状态都会遵循手调值。打印暂停时停转，继续时
  恢复手调值。任务完成、取消或故障终止时关扇并清除手调值。Klipper 重启
  或断电续打后恢复自动限速，可以在触屏重新手调。
• Fluidd 的原有滑块发送普通 G-code。需要在 Fluidd 手动优先时，在控制台输入
  SET_FAN_SPEED FAN=cavity_fan SPEED=0.75 MANUAL=1
  上例设为 75%。SPEED 范围为 0 到 1。
• 顶盖模块与上一版顶盖安装包逐字节相同。内循环、外排继续各自手调优先，
  外排达到临界温度时仍升速保护。已安装该版本顶盖模块时，安装程序保留它。

安装

1. 确认 U1 使用上述原厂构建，等打印结束并回到空闲。保持此前的 Root 和 SSH
   设置，解压安装包，在终端进入解压后的目录。
2. 把下面的地址换成打印机的实际局域网 IP，执行 check。

   U1_IP=192.168.1.123
   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - check' < u1-fans-deploy.py

3. 看到「检查通过，可以安装」后，在同一个终端执行 install。

   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - install' < u1-fans-deploy.py

   看到「安装成功，Klipper 已就绪」后，可以再次运行 check 核对两份模块。

安装会核对完整构建号和文件 SHA-256，通过原厂服务重启 Klipper。安装通过
/oem/.debug 保留系统覆盖层。原厂固件升级后需要重新核对版本和对应安装包。

回滚

只恢复辅助风扇的原厂逻辑，并保留顶盖手调优先补丁。

   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - rollback-aux' < u1-fans-deploy.py

如需把两项都恢复为原厂逻辑，在打印机空闲时执行 rollback-all。

   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - rollback-all' < u1-fans-deploy.py

装机验证

用通用 PLA 切一个短件。第二层起辅助风扇应该显示 50%。测试一次 70% 手调，
暂停、恢复后应回到 70%。取消或结束后应停转。下一个任务再回到自动上限。
安装包已通过原厂源码和模拟 PWM 验证，实际噪声与打印质量需以装机结果为准。

源码

aux-fan-2.2.0.262.patch 基于该版本原厂 fan_generic.py。
purifier-2.2.0.262.patch 基于同构建原厂 purifier.py，应用后得到本版顶盖模块。
