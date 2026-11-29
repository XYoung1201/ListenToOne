# weather-mic-stream（天气 Pi 端，10.0.0.17）

把天气 Pi 上 ReSpeaker 4 Mic Array 的人声通道（第 0 声道）以 RTP（L16 单声道 16 kHz，20 ms 一包）
发给主控 10.0.0.16 的 UDP 5004；主控的 `weather-mic.service` 把它变成麦克风 `weather_mic`。
采集通过 `~/.asoundrc` 里的 dsnoop 设备 `respeaker_shared`，和 `screen-sound-keeper` 共用。

本目录是天气 Pi 上 `~/weather-mic-stream/` 的版本管理副本。

## 看门狗（2026-11-29 新增）

ReSpeaker 偶尔会在 USB/固件层卡死：`arecord` 不报错也不退出，只是不再出数据，
systemd 认为服务正常，主控收不到声音，以前只能重启天气 Pi。现在：

- 连续 `WMS_STALL_SECONDS`（默认 5 秒）读不到音频，或连续 `WMS_SILENT_SECONDS`（默认 10 秒）
  全是精确的 0（数字静音），判定为卡死；
- 对 ReSpeaker 做一次 USB 端口复位（`sudo -n /usr/bin/usbreset 2886:0018`，`WMS_USB_ID=` 留空可关闭）；
- 重启 `WMS_RESTART_UNITS`（默认 `screen-sound-keeper.service`）；
- 以退出码 3 结束，systemd 5 秒后重新拉起本服务。

日志里搜 `event=capture_stall` / `event=usb_reset` 就能看到每次自动恢复。

## 部署

    scp weather_mic_stream.py test_weather_mic_stream.py rasip4:weather-mic-stream/
    ssh rasip4 'cd ~/weather-mic-stream && python3 -m unittest && systemctl --user restart weather-mic-stream'
    ssh rasip4 'journalctl _SYSTEMD_USER_UNIT=weather-mic-stream.service -n 20'

建议同时打开持久化日志，否则重启后之前的日志会丢失：

    ssh rasip4 'sudo mkdir -p /var/log/journal && sudo systemd-tmpfiles --create --prefix /var/log/journal && sudo journalctl --flush'
