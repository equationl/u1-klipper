Snapmaker U1 顶盖、辅助散热和电源风扇补丁
适用原厂固件 2.2.0.262_20261207151246

安装

1. 结束打印和暂停待恢复的任务，确认机器空闲。开启打印机的高级模式和 Root，
   在电脑终端进入解压目录，将下方的地址换为打印机的实际局域网 IP。

   U1_IP=192.168.1.123

2. 检查顶盖及辅助风扇补丁。看到「检查通过，可以安装」后执行 install。
   看到「两项补丁已安装」时可直接进行下一步。

   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - check' < u1-fans-deploy.py
   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - install' < u1-fans-deploy.py

3. 检查电源风扇补丁。看到「当前空闲，可以安装」后执行 install。
   安装器会核对原厂风扇设置、备份配置并重启 Klipper。看到「安装完成」后可再次
   执行 check，核对已启用的模式。若已显示「补丁已就绪」，可以直接使用。

   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - check' < u1-psu-fan-2.2.0.262-deploy.py
   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - install' < u1-psu-fan-2.2.0.262-deploy.py

使用

• 顶盖外排和内循环在打印中各自保留最新手动值。仓温达到告警温度时，外排仍会
  升到允许的最大功率。打印结束后清除手动值。
• 辅助风扇的自动稳态功率上限为 50%。打印中可以从触屏手调到 0–100%，或在
  Fluidd 控制台使用 SET_FAN_SPEED FAN=cavity_fan SPEED=0.75 MANUAL=1。
  暂停时停转，恢复时还原手动值，结束后清除。起转脉冲沿用原厂逻辑。
• 电源风扇首次安装默认启用静音。在 Fluidd 宏面板使用 PSU_FAN_QUIET 和
  PSU_FAN_STOCK 切换静音与原厂策略。重启后读取最后保存的模式。在控制台
  执行 SET_PSU_FAN_MODE 可查询模式。
• 静音模式下，至少三个喷头目标温度严格高于 45°C 且至少一个严格高于 260°C
  时为 100% PWM。其他情况下，至少一个目标高于 45°C 时为 40%，否则为 0%。
  原厂短暂的全功率起转脉冲仍会执行。
• Fluidd「风扇和输出」中的 Power Fan 显示 PWM 百分比。静音模式在部分加热
  组合下低于原厂输出，电源长期高负载下的散热余量尚未测量。

回滚

打印机空闲时，可按需执行相应的命令。

只还原辅助风扇。

   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - rollback-aux' < u1-fans-deploy.py

还原顶盖和辅助风扇。

   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - rollback-all' < u1-fans-deploy.py

卸载电源风扇补丁和宏。日常切回原厂电源风扇策略可以用 PSU_FAN_STOCK。

   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - rollback' < u1-psu-fan-2.2.0.262-deploy.py

包内提供修改后的 Klipper 模块和基于对应原厂版本的补丁。
