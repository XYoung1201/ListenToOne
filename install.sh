#!/usr/bin/env bash
# ListenToOne 一键安装脚本（树莓派 OS Bookworm / Debian 12，64 位）
#   ./install.sh            标准安装（小模型约 42MB）
#   ./install.sh --big      额外下载大模型 vosk-model-cn-0.22（约 1.3GB，更准但更慢、占内存约 3GB）
#   ./install.sh --no-dictation   不下载听写（Ctrl+Alt）用的 SenseVoice 模型（约 160MB）
#   VOSK_MIRROR=https://你的镜像/vosk/models ./install.sh   使用镜像下载模型
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}/listentoone"
MODELS="$DATA/models"
MIRROR="${VOSK_MIRROR:-https://alphacephei.com/vosk/models}"
SMALL="vosk-model-small-cn-0.22"
BIG="vosk-model-cn-0.22"
DICT="sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
DICT_URL="${SHERPA_MIRROR:-https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models}"
WANT_BIG=0
WANT_DICT=1
for a in "$@"; do
  case "$a" in
    --big) WANT_BIG=1 ;;
    --no-dictation) WANT_DICT=0 ;;
  esac
done

say() { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }

say "安装系统依赖（需要 sudo）"
sudo apt-get update
PKGS=(python3-venv python3-pip python3-tk python3-numpy python3-evdev python3-dev
      libportaudio2 pulseaudio-utils unzip wget libnotify-bin wl-clipboard wtype xdotool xclip wlr-randr v4l-utils)
for p in "${PKGS[@]}"; do
  sudo apt-get install -y "$p" || echo "  (跳过不可用的软件包 $p)"
done

say "创建 Python 虚拟环境 $DIR/.venv"
python3 -m venv --system-site-packages "$DIR/.venv"
"$DIR/.venv/bin/pip" install --upgrade pip
"$DIR/.venv/bin/pip" install -r "$DIR/requirements.txt"

download_model() {
  local name="$1"
  if [[ -d "$MODELS/$name" ]]; then
    echo "  模型已存在: $MODELS/$name"; return
  fi
  mkdir -p "$MODELS"
  say "下载 Vosk 模型 $name"
  wget -c -O "$MODELS/$name.zip" "$MIRROR/$name.zip"
  unzip -q -o "$MODELS/$name.zip" -d "$MODELS"
  rm -f "$MODELS/$name.zip"
}
download_model "$SMALL"
[[ $WANT_BIG == 1 ]] && download_model "$BIG"

if [[ $WANT_DICT == 1 && ! -d "$MODELS/$DICT" ]]; then
  say "下载听写模型 $DICT（约 160MB）"
  wget -c -O "$MODELS/$DICT.tar.bz2" "$DICT_URL/$DICT.tar.bz2"
  tar xjf "$MODELS/$DICT.tar.bz2" -C "$MODELS"
  rm -f "$MODELS/$DICT.tar.bz2"
fi

say "配置 /dev/uinput 与输入设备权限（用于 Wayland 下模拟键鼠、监听 Ctrl）"
echo uinput | sudo tee /etc/modules-load.d/listentoone.conf >/dev/null
sudo modprobe uinput || true
echo 'KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"' \
  | sudo tee /etc/udev/rules.d/99-listentoone-uinput.rules >/dev/null
sudo udevadm control --reload-rules && sudo udevadm trigger || true
sudo usermod -aG input,video "$USER"   # video：访问 /dev/cec*（投影仪 HDMI-CEC）

say "安装命令 ~/.local/bin/listentoone"
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/listentoone" <<SH
#!/usr/bin/env bash
cd "$DIR" && exec "$DIR/.venv/bin/python" -m listentoone "\$@"
SH
chmod +x "$HOME/.local/bin/listentoone"

say "添加菜单项与开机自启"
mkdir -p "$HOME/.local/share/applications" "$HOME/.config/autostart" "$HOME/.local/state"
cat > "$HOME/.local/share/applications/listentoone.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=ListenToOne 语音指令配置
Comment=设置语音选项与对应动作
Exec=$HOME/.local/bin/listentoone gui
Icon=audio-input-microphone
Terminal=false
Categories=Utility;
DESK
cat > "$HOME/.config/autostart/listentoone.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=ListenToOne 语音服务
Exec=sh -c 'sleep 5; $HOME/.local/bin/listentoone run >> $HOME/.local/state/listentoone.log 2>&1'
Terminal=false
X-GNOME-Autostart-enabled=true
DESK

say "安装完成！"
cat <<TXT
  1. 请【注销并重新登录】（或重启）使 input 组权限生效。
  2. 打开菜单 “附件 → ListenToOne 语音指令配置”，或运行：listentoone gui
  3. 设置好选项后，按住 Ctrl 说出选项名称，松开即执行；按住 Ctrl+Alt 说话则把文字输入到当前窗口。
  4. 局域网网页编辑器：http://本机IP:8765/（密码见日志或设置 web_password）
  日志：~/.local/state/listentoone.log
TXT
