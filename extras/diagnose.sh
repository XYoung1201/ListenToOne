#!/usr/bin/env bash
# ListenToOne 分层体检：Ctrl+Alt 没响时，在主控 Pi 上运行
#   bash ~/ListenToOne/extras/diagnose.sh [小时数，默认 24]
# 只读，不重启任何服务。按层给出证据：硬件/供电 → 输入设备 → 软件判定 → 网络麦克风 → 输出音箱。
H=${1:-24}
LOG=${LISTENTOONE_LOG:-$HOME/.local/state/listentoone.log}
MIC_PI=${MIC_PI:-10.0.0.17}
sec() { printf '\n===== %s =====\n' "$1"; }
cnt() { local n; n=$(grep -cE "$1" "$TMP" 2>/dev/null); echo "${n:-0}"; }

TMP=$(mktemp); trap 'rm -f "$TMP"' EXIT
# 日志只有时分秒，按行数近似取最近一段
tail -n 20000 "$LOG" > "$TMP" 2>/dev/null

sec "1. 树莓派硬件 / 供电"
uptime
command -v vcgencmd >/dev/null && { vcgencmd get_throttled; vcgencmd measure_temp; }
echo "（get_throttled 非 0x0 表示出现过欠压/降频：0x50000=曾欠压，0x50005=现在仍欠压）"
journalctl -k --since "-${H}h" --no-pager 2>/dev/null \
  | grep -iE 'under-voltage|voltage|usb .*disconnect|reset (high|full|super)-speed|xhci.*(error|died)|over-current' | tail -n 30

sec "2. 输入设备（键盘 / PadDesk 虚拟键盘）"
grep -E '^N: Name' /proc/bus/input/devices | sed 's/^N: Name=//'
echo "--- 服务日志里的接入/断开："
grep -E '输入设备(接入|断开)|读取输入设备' "$TMP" | tail -n 20
echo "--- 内核里的输入设备增删："
journalctl -k --since "-${H}h" --no-pager 2>/dev/null | grep -iE 'input: |hid-generic|usbhid' | tail -n 15

sec "3. 软件判定（按了 Ctrl 之后程序怎么处理的）"
printf '成功开始（正在听/听写）: %s\n' "$(cnt '正在听')"
printf '按太短（min_hold）:        %s\n' "$(cnt '短于 .* 秒（min_hold）')"
printf '按住却作废（混了其他键）:   %s\n' "$(cnt '本次作废')"
printf '执行/输入期间按下又松开:    %s\n' "$(cnt '按下又松开')"
printf '执行/输入结束后补上:        %s\n' "$(cnt '补上这次按键')"
printf '开始录音/提示音变慢:        %s\n' "$(cnt '开始录音用了|提示音比预期晚')"
printf '处理出错（Traceback）:      %s\n' "$(cnt 'Traceback|处理语音时出错')"
grep -E '心跳' "$TMP" | tail -n 3
grep -E '本次作废|短于|按下又松开|开始录音用了|提示音比预期晚' "$TMP" | tail -n 15
pgrep -af 'listentoone' | grep -v diagnose || echo "!! ListenToOne 没在运行"

sec "4. 网络麦克风（天气 Pi → RTP → weather_mic）"
printf '麦克风没数据/重开:          %s\n' "$(cnt '没有送来数据|重新打开|意外退出')"
printf '录到零声音:                 %s\n' "$(cnt '几乎为零')"
grep -E '没有送来数据|重新打开|意外退出|几乎为零' "$TMP" | tail -n 10
ping -c 20 -i 0.2 -W 1 "$MIC_PI" | tail -n 2
systemctl --user is-active weather-mic.service 2>/dev/null | sed 's/^/weather-mic.service: /'
ssh -o BatchMode=yes -o ConnectTimeout=4 rasip4 \
  "journalctl _SYSTEMD_USER_UNIT=weather-mic-stream.service --since '-${H}h' --no-pager | grep -cE 'capture_stall|usb_reset' | sed 's/^/天气 Pi 麦克风自动恢复次数: /'; vcgencmd get_throttled" 2>/dev/null \
  || echo "（连不上天气 Pi，跳过）"

sec "5. 输出音箱（提示音）"
pactl get-default-sink 2>/dev/null
pactl list short sinks 2>/dev/null
grep -E '提示音输出设备|提示音播放|查不到默认输出|PipeWire 可能卡住' "$TMP" | tail -n 10

sec "怎么看"
cat <<'TXT'
- 第 3 节“成功开始”在涨、但你没听到“滴” → 输出音箱这一层（看第 5 节的设备名和失败记录）。
- 第 3 节有“按太短 / 作废 / 按下又松开” → 软件判定，日志写了原因。
- 第 3 节什么都没多出来，第 2 节有“断开” → 键盘 / PadDesk 的设备或链路掉了。
- 第 3 节都没多出来，第 2 节也正常 → 按键没送到 Pi（PadDesk 到 Pi 的局域网链路），用 sudo evtest 看原始事件。
- 第 4 节有“没有送来数据 / 零声音” → 滴响了但录不到音，是网络麦克风那一路。
- 第 1 节 throttled 非 0x0 或有 USB disconnect → 供电/USB 硬件。
TXT
