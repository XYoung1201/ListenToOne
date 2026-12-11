# ListenToOne · 按住 Ctrl，说一句话，执行一串操作

在 **树莓派 5** 上离线运行的语音指令启动器。先设定若干“待选项”（文字 + 拼音 + 可选录音样本），每个选项绑定一串动作（打开网页 / 软件 / 程序，或任意键盘鼠标组合操作，可录制、可编辑）。之后 **按住 Ctrl 说出选项**，松开后程序找出最可能的选项并执行它的动作。

- 🔒 **完全离线**：语音识别使用 [Vosk](https://alphacephei.com/vosk/) 中文模型，树莓派 5 上识别一句话约 0.3~1 秒。
- 🎯 **三重匹配**：
  1. 自由识别结果 → 转拼音 → 与选项拼音做 **音节级模糊匹配**（同音字、平翘舌、前后鼻音、n/l 不分都能容错，多说几个字也能匹配，比如“帮我打开浏览器”）；
  2. 用全部选项构造 **约束语法** 再识别一次，大幅提升命中率；
  3. 你为选项录的 **录音样本** 用 MFCC + DTW 与本次语音比对，口音重、生僻词、方言也能认。
- ⌨️ **按住说话不影响快捷键**：Ctrl+C、Ctrl+单击 等组合会被自动识别并忽略，只有“单独按住 Ctrl”才触发。
- 🖱️ **丰富的动作**：打开网页、打开文件、运行命令、组合键、输入文字（含中文）、鼠标移动/点击/滚轮、等待、**投影仪开关机（HDMI-CEC）**、**博联红外遥控（发射/学习）**，以及 **录制的键鼠宏**。
- 🖥️ **X11 与 Wayland 都支持**：树莓派 OS Bookworm 默认的 Wayland（wayfire / labwc）下通过 evdev + uinput 工作；X11 下用 pynput。
- 🪟 **图形化配置**：tkinter 编辑器，可录样本、录宏、在屏幕上拾取坐标、按键捕获、按住按钮测试识别。

## 安装

```bash
git clone https://github.com/XYoung1201/ListenToOne.git
cd ListenToOne
./install.sh          # 想要更高准确率可用 ./install.sh --big 额外下载 1.3GB 大模型
```

安装脚本会：安装系统依赖 → 创建 `.venv` 并安装 Python 包 → 下载 Vosk 中文小模型到 `~/.local/share/listentoone/models/` → 配置 `/dev/uinput` 权限并把当前用户加入 `input` 组 → 添加菜单项和开机自启。

> **装完后请注销重新登录（或重启）**，让 `input` 组权限生效。
>
> 国内下载模型慢可以设置镜像：`VOSK_MIRROR=https://你的镜像地址 ./install.sh`，或手动下载 `vosk-model-small-cn-0.22.zip` 解压到 `~/.local/share/listentoone/models/`。

需要一个麦克风（USB 麦克风 / USB 声卡 / 带麦克风的耳机均可，树莓派 5 本身没有麦克风输入）。

## 使用

```bash
listentoone gui        # 打开配置编辑器（菜单：附件 → ListenToOne 语音指令配置）
listentoone run        # 启动语音服务（安装后会开机自启）
```

1. 在编辑器左侧 **新增** 选项，填写 **文字**（如“打开音乐”）。拼音会自动生成，遇到多音字可以手动修改，多个读法用 `|` 分隔；**别名** 用逗号分隔，说任意一个都能触发。
2. （可选）点 **● 录音**，自己说 2~3 遍这个选项，作为样本。
3. 在 **动作** 区添加动作，或点 **⏺ 录制键鼠宏** 直接把你的操作录下来（按 Esc 结束）。双击动作可编辑，可调整顺序，**▶ 试运行全部** 可以立即验证。
4. 点 **💾 保存**。运行中的语音服务会自动重新加载配置，无需重启。
5. **按住 Ctrl**（听到高音“嘀”）→ 说出选项 → **松开**（听到低音“嘀”）。成功会有上扬的提示音和桌面通知；没听清是低沉的提示音。

工具栏的 **🎤 按住测试识别** 可以在不执行动作的情况下查看识别文字和每个选项的得分，方便调整。

### 听写：按住 Ctrl+Alt 说话，文字直接输入

**同时按住 Ctrl 和 Alt**（先按哪个都行，听到高音“嘀嘀”两声）→ 说一段话 → 松开（低音“嘀嘀”），识别出的文字会输入到当前光标所在的窗口。单独按住 Ctrl 仍然是语音指令。期间按了其他键（比如 Ctrl+Alt+T）则作废，不影响原来的快捷键。

- 听写用高精度离线模型 [SenseVoice-Small](https://github.com/k2-fsa/sherpa-onnx)（sherpa-onnx，int8，约 230MB），支持中、英、日、韩、粤语，**自带标点和数字规整**（“下午三点”→“下午3点”）。
- 树莓派 5 上实测：10 秒语音识别约 0.4 秒，5 秒约 0.25 秒；常驻内存多占约 400MB。
- 设置项：`dictation_enabled`、`dictation_key`（默认 `alt`）、`dictation_model`、`dictation_threads`（4）、`dictation_language`（`auto`/`zh`/`en`/…）。
- 中文输入在 Wayland 下依赖 `wtype`（安装脚本已安装），X11 下用 `xdotool`。

### 局域网网页编辑器

语音服务运行时会同时开启一个网页编辑器，在同一局域网的手机或电脑浏览器里就能修改配置：选项文字、拼音、别名、录音样本（录制 / 上传 / 试听 / 删除）和动作，还能测试匹配、立即执行某个选项。

- 地址：`http://树莓派IP:8765/`（启动日志 `~/.local/state/listentoone.log` 里会打印完整地址）
- 登录：用户名随意，密码是设置里的 `web_password`（首次启动自动生成，也写在日志里；可在网页「设置」或配置文件里修改）
- 只接受局域网（私有地址）和本机的连接；保存后语音服务自动重新加载
- 录音样本有三种方式：
  - **树莓派麦克风录音**（推荐）：用语音服务正在用的麦克风录，和实际使用条件一致，不需要 https；
  - **浏览器录音**：浏览器只允许 https 页面使用麦克风，需要把 `web_https` 设为 `true`，重启服务后用 `https://` 地址访问（自签名证书，首次访问时在浏览器里选择“继续访问”）；
  - **上传**：手机录音 App 录好的文件（浏览器能播放的格式都行），会自动转成 16 kHz WAV。
- 设置项：`web_enabled`（默认开启）、`web_port`（8765）、`web_https`（false）、`web_password`
- 不想启动语音服务、只开编辑器：`listentoone web`

### 动作类型

| 类型 | 说明 | 示例 |
|---|---|---|
| `open_url` | 用默认浏览器打开网页 | `{"type":"open_url","url":"https://www.bilibili.com"}` |
| `open` | 用默认程序打开文件/目录 | `{"type":"open","target":"~/Music"}` |
| `run` | 运行程序或 Shell 命令 | `{"type":"run","command":"vlc ~/a.mp4","wait":false}` |
| `hotkey` | 组合键 / 单键 | `{"type":"hotkey","keys":"ctrl+alt+t"}` |
| `key_down` / `key_up` | 按下 / 松开某键 | `{"type":"key_down","key":"shift"}` |
| `type_text` | 输入文字（支持中文） | `{"type":"type_text","text":"你好"}` |
| `mouse_move` | 移动到屏幕坐标 | `{"type":"mouse_move","x":640,"y":360}` |
| `click` | 点击，可指定坐标和次数 | `{"type":"click","button":"left","count":2,"x":100,"y":200}` |
| `scroll` | 滚轮，正数向上 | `{"type":"scroll","dy":-5}` |
| `delay` | 等待秒数 | `{"type":"delay","seconds":1.5}` |
| `macro` | 回放录制的键鼠宏 | `{"type":"macro","speed":1.0,"events":[...]}` |
| `projector` | 投影仪/电视电源（HDMI-CEC）：`on` 开机、`off` 待机、`toggle` 切换、`status` 查询并通知 | `{"type":"projector","power":"on"}` |
| `ir` | 通过博联 RM 红外遥控发射红外码（码名或博联 hex），`repeat` 为重复次数 | `{"type":"ir","device":"ciwo","code":"pc_power"}` |

#### 投影仪（HDMI-CEC）

树莓派通过 HDMI 线用 CEC 控制投影仪开关机，不需要红外或网络。设置里 `cec_device` 是 HDMI 口（HDMI0=0，HDMI1=1，默认 1），`cec_address` 是投影仪的 CEC 逻辑地址（一般为 0）。CEC 注册（`cec-ctl -d1 --playback`）重启后会失效，语音服务启动时会自动执行（`cec_init`），命令失败时也会自动重新注册再试一次。网页编辑器里点 **+ 预设** 可一键添加“打开投影仪 / 关闭投影仪 / 投影仪状态”三个选项，含投影仪动作的选项下方有 **查询投影仪状态** 按钮。需要 `v4l-utils` 且用户在 `video` 组（install.sh 已处理）。

按键名：`ctrl` `shift` `alt` `super`（Win 键）`enter` `esc` `tab` `space` `backspace` `delete` `home` `end` `page_up` `page_down` `up` `down` `left` `right` `f1`~`f12` `volume_up` `volume_down` `mute` `play_pause` `next` `prev`，以及字母、数字和符号键。

#### 博联红外（RM mini 3 / RM4 mini）

树莓派通过局域网直接控制博联 RM 红外遥控（协议移植自 broadlink-rm-core，不走云端、无需额外依赖）。设备和红外码保存在 `~/.config/listentoone/ir.json`，不存在时内置三台设备：`ciwo` 次卧（10.0.0.4，RM4 mini）、`zhuwo` 主卧（10.0.0.7，RM4 mini）、`keting` 客厅（10.0.0.11，RM mini 3），以及次卧工作站开关遥控器的 11 个红外码（`pc_power` 电源、`pc_ok`、`pc_volume_up` 等）。点 **+ 预设** 会添加 **打开工作站**（次卧发射 `pc_power`）。

网页编辑器里红外动作下方有 **测试发送**、**学习新按键…**（20 秒内把遥控器对准博联设备按一下，学到的码自动保存并选中）和 **设备在线吗**。命令行：

```bash
listentoone ir status            # 检查所有红外设备是否在线
listentoone ir send pc_power     # 发射红外码（默认用码所属的设备）
listentoone ir learn zhuwo ac_on --label 空调开
listentoone ir codes             # 列出设备与红外码
```

设备 IP 变了就改 `ir.json` 里的 `devices`（`key`、`name`、`host`、`mac`、`devtype`）。认证失败通常是博联 App 里开了“锁定设备”，关掉即可。

### 配置文件

所有内容保存在 `~/.config/listentoone/config.json`（录音样本在同目录 `samples/` 下），可以直接编辑或备份。示例见 [`examples/config.example.json`](examples/config.example.json)。主要设置项（编辑器里 ⚙ 设置 也可修改）：

| 设置 | 默认 | 说明 |
|---|---|---|
| `trigger_key` | `ctrl` | 按住说话的键：`ctrl`（左右都行）、`ctrl_r`、`alt_r`、`f12`… |
| `min_hold` | `0.35` | 按住不足这么多秒视为普通按键，不触发 |
| `release_tail` | `0.4` | 松开后再多收这么多秒再识别（网络麦克风的声音比按键晚 0.3–0.4 秒到，太小会切掉最后一个字） |
| `min_score` | `0.65` | 最佳选项得分低于此值不执行 |
| `min_margin` | `0.05` | 最佳选项需领先第二名多少才执行 |
| `text_weight` / `audio_weight` | `0.6` / `0.4` | 文字匹配与录音样本的权重 |
| `fuzzy_pinyin` | `true` | 平翘舌、前后鼻音、n/l、f/h 模糊 |
| `use_grammar` | `true` | 用候选项约束识别 |
| `input_device` | `null` | 麦克风：`null` 为系统默认；PortAudio 编号；或 `pulse:源名称` 直接用 PipeWire 里的麦克风（蓝牙、网络、虚拟麦克风）。`listentoone devices` 可查看 |
| `listen_backend` / `input_backend` | `auto` | 按键监听 / 模拟输入方式（见下） |
| `model_path` | 小模型路径 | 换成大模型目录即可提升准确率 |

## 其他命令

```bash
listentoone web                  # 只启动局域网网页编辑器
listentoone devices              # 列出麦克风、会话类型、屏幕分辨率
listentoone match "打开浏览器"    # 只用文字测试匹配打分
listentoone test --seconds 3     # 录 3 秒测试识别 + 匹配
listentoone run --dry-run        # 只识别不执行
listentoone record-macro         # 在终端录制宏，输出 JSON
listentoone exec "打开浏览器"     # 直接执行某个选项的动作
```

不想安装也可以在仓库目录下用 `./run.sh gui`、`./run.sh run`。

## 工作原理

```
按住 Ctrl ──► 开始录音（含 0.3 秒预录，不吞第一个字）
   │  期间按了其他键/鼠标 → 作废（是普通快捷键）
松开 Ctrl ──► Vosk 自由识别 + 约束语法识别
          ──► 拼音音节级模糊匹配（加权编辑距离，支持“多说几个字”）
          ──► 录音样本 MFCC + DTW 比对（若有样本）
          ──► 综合得分最高且超过阈值 → 依次执行动作
```

| 环境 | 按键监听 | 模拟输入 |
|---|---|---|
| X11 | pynput | pynput（坐标精确） |
| Wayland（树莓派 OS 默认） | evdev 直接读 `/dev/input`（需 `input` 组） | uinput 虚拟键盘 + 绝对坐标鼠标 |

## 常见问题

- **按 Ctrl 没反应**：确认已重新登录使 `input` 组生效（`groups` 里应有 `input`）；查看日志 `~/.local/state/listentoone.log`；可在终端运行 `listentoone -v run` 观察。
- **“无法打开麦克风”**：运行 `listentoone devices`，在设置里把 `input_device` 设为麦克风编号，或列表里的 `pulse:名称`。树莓派 OS 默认没装 `pipewire-alsa`，这时 PortAudio 只能看到 HDMI 等硬件声卡，蓝牙/网络/虚拟麦克风只在 PipeWire 里可见；`input_device` 留空时程序会自动改用 PipeWire 的默认麦克风（通过 `parec`），提示音也走 PipeWire 的默认输出（比如蓝牙音箱）。
- **Wayland 下鼠标坐标不准**：在设置里手动填写 `screen_width` / `screen_height`（多显示器时为整个桌面的尺寸）。在 Wayland 下录制宏时，鼠标移动记录为相对位移，回放可能有偏差；点击位置建议用“在屏幕上拾取坐标”添加 `click` 动作。
- **中文输入不出来**：安装 `wtype`（Wayland）或 `xdotool`（X11），或者 `wl-clipboard` / `xclip`（走剪贴板粘贴）。安装脚本已尝试安装这些包。
- **识别不准**：给选项起有区分度的名字（3~5 个字最佳），添加别名，录 2~3 个样本；或换用大模型 `./install.sh --big` 后在设置里修改 `model_path`。
- **开机没有自动启动**：确认 `~/.config/autostart/listentoone.desktop` 存在；也可以手动把 `listentoone run &` 加到桌面环境的自启动脚本中。

## 开发

```bash
python3 -m venv --system-site-packages .venv && .venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest -q
```

代码结构：

```
listentoone/
  __main__.py   命令行入口
  daemon.py     后台服务主流程
  asr.py        Vosk 识别（自由 + 约束语法）
  matcher.py    拼音模糊匹配、样本比对、综合打分
  audio.py      录音、WAV、提示音、MFCC/DTW
  inputsrc.py   全局键鼠事件（pynput / evdev）、按住说话、宏录制
  injector.py   模拟键鼠（pynput / uinput）
  actions.py    动作定义与执行
  keys.py       统一按键命名
  config.py     配置读写
  gui.py        tkinter 配置编辑器
```

## 许可

MIT

### Ctrl+Alt 没响时怎么查

在主控 Pi 上运行 `bash ~/ListenToOne/extras/diagnose.sh`，它按“供电/硬件 → 输入设备 → 软件判定 → 网络麦克风 → 输出音箱”逐层列出证据，最后给出怎么判断。服务每小时还会写一行“心跳”，日志长时间空白时能分清是没人按还是按键没收到。
