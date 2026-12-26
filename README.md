# U1 自定义风扇控制

本分支汇总 U1 顶盖外排和内循环手动优先、辅助散热风扇限速与手动优先，以及电源散热风扇静音策略。使用经过对应原厂固件校验的 Klipper Python 模块进行安装，可直接配合原厂 Snapmaker Orca 耗材和机型预设使用。

## 修改内容

**顶盖外排风扇和内循环风扇**（[purifier.py](klippy/extras/purifier.py)）

- 打印中手动调整两只风扇中的任意一只后，该风扇优先使用最新手动值。两只风扇各自独立记录，打印任务结束后清除手动设定。
- 强冷和弱冷均使用固件的冷却模式。当平均仓温达到起始 G-code 所设的 `ALARM_TEMP` 时，外排风扇仍会升到允许的最大功率，温度回落后恢复手动值。持续超温的告警和暂停保护仍生效。
- 内循环的手动值可以跨冷却、预热和保温模式保留。预热和保温模式的外排风扇按原厂策略关闭。未连接顶盖时保留原厂检测和控制逻辑。
- 当前源码包含 2.2.0.262 原厂的顶盖连接去抖计数复位及日志改进。

**机身侧面的辅助散热风扇**（[fan_generic.py](klippy/extras/fan_generic.py)）

- 对应 Klipper 的 `cavity_fan` 和 G-code 的 `M106 P2`。自动调速的稳态 PWM 功率上限为 50%，例如切片要求 70% 时实际设为 50%。耗材预设要求 0% 或低于 50% 时，按原设定执行。
- 打印中通过触屏手动调速可使用 0–100%。后续切片指令、换料和风扇状态恢复均以手动值为准。暂停时停转，继续打印时恢复手动值。任务完成、取消、故障终止或 Klipper 重启后清除该设定。
- 原厂的短暂起转脉冲照常执行，起转时可能短暂达到 100%。喷头上的主散热风扇仍由切片器控制，其悬垂、桥接和短层冷却策略照常运行。

**电源散热风扇**（[heater_fan.py](klippy/extras/heater_fan.py)、[u1_psu_fan.py](klippy/extras/u1_psu_fan.py)）

- 静音模式按四个喷头的目标温度调速。至少三个目标 **>45°C** 且至少一个 **>260°C** 时给 100% PWM。其余情况下，有目标 **>45°C** 给 40%，否则停转。起转时沿用原厂短暂的全功率脉冲。
- 首次安装默认启用静音。Fluidd 宏 `PSU_FAN_QUIET` 和 `PSU_FAN_STOCK` 分别切换到静音和原厂策略，重启后读取最后保存的模式。静音策略在部分加热组合下会比原厂输出更低，电源长期高负载下的散热余量尚未测量。

## 固件兼容性

| 原厂固件版本 | 支持的修改 | 安装脚本 |
| --- | --- | --- |
| V2.1.0、V2.1.2 | 顶盖内外循环手动优先 | [u1-purifier-deploy-2.1.x.py](scripts/u1-fan-control/u1-purifier-deploy-2.1.x.py) |
| 2.2.0.262_20261207151246 | 顶盖手动优先 | [u1-purifier-deploy-2.2.0.262.py](scripts/u1-fan-control/u1-purifier-deploy-2.2.0.262.py) |
| 2.2.0.262_20261207151246 | 顶盖手动优先和辅助风扇限速、手动优先 | [u1-fans-deploy.py](scripts/u1-fan-control/u1-fans-deploy.py) |
| 2.2.0.262_20261207151246 | 顶盖外排、内循环、辅助散热和电源风扇 | [完整安装包 `U1-fan-control-2.2.0.262-install.zip`](https://github.com/equationl/u1-klipper/releases/latest)，内含两个安装脚本 |

安装器检查固件版本及目标模块的 SHA-256。2.2 版安装器还要求完整构建号匹配。其它构建需要重新基于对应的原厂模块验证后适配。

## 安装

在电脑上解压完整安装包后，按包内 `README.txt` 依次安装顶盖及辅助风扇和电源风扇。下文也可用于按需安装其中一组，或安装旧固件版本的顶盖补丁。

### 顶盖及辅助风扇安装

1. 等待打印机空闲，包括结束暂停待恢复的任务。通过机身触屏的「设置 → 设备维护」开启高级模式和 Root 权限，记下 U1 的局域网 IP。
2. 在电脑终端进入解压目录，将 IP 换成打印机的实际地址。从仓库直接运行时，给脚本路径加上 `scripts/u1-fan-control/`。如只安装顶盖补丁或使用 2.1.x 固件，按上表选择脚本。

   ```sh
   U1_IP=192.168.1.123
   U1_DEPLOY_SCRIPT=u1-fans-deploy.py
   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - check' < "$U1_DEPLOY_SCRIPT"
   ```

3. 使用打印机的 Root SSH 密码登录，看到「检查通过，可以安装」后再运行安装命令。

   ```sh
   ssh -T "root@$U1_IP" '/usr/bin/python3 -B - install' < "$U1_DEPLOY_SCRIPT"
   ```

4. 看到「安装成功，Klipper 已就绪」后，可再次执行 `check` 核对已安装的模块。安装器会通过原厂 `S60klipper` 服务重启 Klipper。组合安装支持直接覆盖已安装同版顶盖补丁的环境，匹配的顶盖模块会被跳过。

安装器将修改写入系统覆盖层，并用 `/oem/.debug` 使其在普通重启后保留。升级原厂系统固件可能清除覆盖层。升级后先运行匹配新固件版本的 `check` 再安装。

### 电源风扇安装

完整安装包中包含电源风扇脚本。已安装同构建的顶盖和辅助风扇补丁时，可以直接运行该脚本。

在解压后的目录执行以下命令，替换 `U1_IP`。看到「当前空闲，可以安装」后再运行 `install`。安装器会核对电源风扇的原厂调速设置，更新当前配置和同名的开机源配置，重启 Klipper，再核对宏和保存的模式。

```sh
U1_IP=192.168.1.123
U1_PSU_DEPLOY_SCRIPT=u1-psu-fan-2.2.0.262-deploy.py
ssh -T "root@$U1_IP" '/usr/bin/python3 -B - check' < "$U1_PSU_DEPLOY_SCRIPT"
ssh -T "root@$U1_IP" '/usr/bin/python3 -B - install' < "$U1_PSU_DEPLOY_SCRIPT"
```

## 使用

在打印过程中直接从触屏手调相应风扇即可。顶盖的内循环和外排也可以通过 Klipper 控制台设置，`SPEED` 范围为 0 到 1。

```gcode
SET_PURIFIER FAN=exhaust SPEED=0.25
SET_PURIFIER FAN=inner SPEED=0.30
```

辅助风扇可在需要更大风量时手调到 70% 或其它值。例如下方命令可在 Fluidd 控制台建立本次打印的 75% 手动优先值。Fluidd 的原有风扇滑块发送普通 `SET_FAN_SPEED` 命令，因此如需手动优先请通过触屏或该显式命令操作。

```gcode
SET_FAN_SPEED FAN=cavity_fan SPEED=0.75 MANUAL=1
```

断电续打或 Klipper 重启后，辅助风扇会从自动限速开始，可重新手调。降低 PLA 等耗材的侧向冷却风量可能影响长桥和陡悬垂，可以用相同 G-code 对比自动 50% 与手动 70% 的成品。

电源风扇模式可以在 Fluidd 的「宏」面板一键切换。在控制台执行 `SET_PSU_FAN_MODE` 可查询模式。在「风扇和输出」的 `Power Fan` 卡片可查看当前 PWM 百分比，也可查询 Moonraker 的 `/printer/objects/query?heater_fan%20power_fan=speed,rpm`，将 `speed` 乘以 100。`rpm` 为 `null` 时没有实测转速数据。

## 回滚

打印机空闲时，用组合安装脚本单独恢复辅助风扇到原厂逻辑，并保留顶盖补丁。

```sh
ssh -T "root@$U1_IP" '/usr/bin/python3 -B - rollback-aux' < "$U1_DEPLOY_SCRIPT"
```

如需将两个模块都恢复为原厂版本，运行以下命令。

```sh
ssh -T "root@$U1_IP" '/usr/bin/python3 -B - rollback-all' < "$U1_DEPLOY_SCRIPT"
```

使用顶盖专用安装脚本时，通过同一个脚本执行 `rollback`。

```sh
ssh -T "root@$U1_IP" '/usr/bin/python3 -B - rollback' < "$U1_DEPLOY_SCRIPT"
```

看到「回滚成功，Klipper 已就绪」表示恢复完成。`/oem/.debug` 管理整个系统覆盖层，单模块回滚通过各自的安装脚本执行。

电源风扇日常切回原厂策略用 `PSU_FAN_STOCK`。要卸载补丁和宏，等机器空闲后执行以下命令。安装器只回滚电源风扇文件与配置块，原先保存的模式可供重装时读取。

```sh
ssh -T "root@$U1_IP" '/usr/bin/python3 -B - rollback' < "$U1_PSU_DEPLOY_SCRIPT"
```

## 重新打包和测试

打包脚本根据通过校验的原厂基线和本分支源码生成 2.2.0.262 的完整安装包，以及只包含顶盖及辅助风扇的组合包。

```sh
python3 scripts/u1-fan-control/build_package.py
```

输出位于 `out/u1-fan-control/`。风扇和安装器模拟测试需要 Python 3.11 或以上版本。安装 `Jinja2` 可运行通过 Klipper 宏切换电源风扇模式的测试。

```sh
python3 -B -m unittest discover -s scripts/u1-fan-control -p 'test_*.py'
```

测试覆盖手动优先、高温保护、辅助风扇限幅、起转、暂停恢复、电源模式与持久化，以及版本和哈希校验、安装共存和单独回滚。实际噪声与打印质量以装机对照结果为准。

---

#  Klipper for Snapmaker U1

This is a project developed based on [Klipper](https://www.klipper3d.org/) specifically for Snapmaker U1.

[![Klipper](docs/img/klipper-logo-small.png)](https://www.klipper3d.org/)

Klipper is a 3d-Printer firmware. It combines the power of a general purpose computer with one or more micro-controllers. See the [features document](https://www.klipper3d.org/Features.html) for more information on why you should use Klipper.

Klipper is Free Software. See the [license](COPYING) or read the [documentation](https://www.klipper3d.org/Overview.html).

## Development

### Host Software

#### Prepare the Cross-compiler

A portion of the host-side code is written in C language and is located in the directory klippy/chelper. To enable this part of the code to run on the main chip of U1, it needs to be compiled using the cross-compiler for the U1 main chip.

The cross-compiler on the U1 host uses aarch64-none-linux-gnu, and its version number is 12.3.rel1. You can download it [here](https://developer.arm.com/downloads/-/arm-gnu-toolchain-downloads). Find the link for the corresponding compilation platform and then download and install it.

#### Compile chelper

Taking the x86_64 Linux compilation environment as an example, suppose aarch64-none-linux-gnu is located in the directory /path/to/arm-gnu-toolchain-12.3.rel1-x86_64-aarch64-none-linux-gnu, and klipper project is located in the directory /path/to/klipper

```
cd /path/to/klipper
make -C klippy/chelper CROSS_COMPILE=/path/to/arm-gnu-toolchain-12.3.rel1-x86_64-aarch64-none-linux-gnu/bin/aarch64-none-linux-gnu-
```

The c_helper.so file was generated in the klippy/chelper directory.

#### Install

The Klipper host software can be installed onto the target system by simply copying it.

- First, you need to log in to the system and stop the klipper process

  ```
  /etc/init.d/S60klipper stop
  ```

- Second, copy the python source files and c_helper to the specified target directory /home/lava/klipper.

- Third, restart the device to start the updated Klipper host. The device uses an overlay file system, so a temporary file /oem/.debug needs to be created to ensure that the updated klipper host is not overwritten.

### Micro-controller Software

#### Prepare the Cross-compiler

Similar to the host software, the micro-controller Software uses gcc-arm-none-eabi to compile the C source program. Its version number is 10.3-2021.10. You can download it [here](https://developer.arm.com/downloads/-/gnu-rm). Find the link for the corresponding compilation platform and then download and install it.

#### Compile

Taking the x86_64 Linux compilation environment as an example, suppose gcc-arm-none-eabi is located in the directory /path/to/gcc-arm-none-eabi-10.3-2021.10-x86_64-linux, and klipper is located in the directory /path/to/klipper.

**Mainboard micro-controller compilation**

```
cd /path/to/klipper
rm -f .config .config.old
cp -f lava/at32f403a_config .config
make CROSS_PREFIX=/path/to/gcc-arm-none-eabi-10.3-2021.10-x86_64-linux/bin/arm-none-eabi- OUT=out_at32f403a/
cp -f out_at32f403a/klipper.bin out_at32f403a/at32f403a.bin
```

**Extruder micro-controller compilation**

```
cd /path/to/klipper
rm -f .config .config.old
cp -f lava/at32f415_config .config
make CROSS_PREFIX=/path/to/gcc-arm-none-eabi-10.3-2021.10-x86_64-linux/bin/arm-none-eabi- OUT=out_at32f415/
cp -f out_at32f415/klipper.bin out_at32f415/at32f415.bin
```

#### Install

- First, copy the firmware files at32f415.bin and at32f403a.bin to the device.

- Second, you need to log in to the system and stop the klipper process

  ```
  /etc/init.d/S60klipper stop
  ```

- Third, burn the firmware into the microcontroller. Suppose at32f403a.bin and at32f415.bin are located in the /tmp directory.

    - burn firmware onto the motherboard microcontroller.

      ```
      systemUpgrade.sh upgrade mcu0 /tmp/at32f403a.bin
      ```

    - burn firmware onto the first extruder microcontroller.

      ```
      systemUpgrade.sh upgrade head0 /tmp/at32f415.bin
      ```

      For the other extruders, the "head0" parameter needs to be replaced to "head1", "head2" or "head3".

- Fourth, restart the firmware or restart the device. A temporary file "/oem/.skip_checking_mcu" needs to be created to disable the firmware matching check.
