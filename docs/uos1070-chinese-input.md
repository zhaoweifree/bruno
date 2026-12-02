# UOS 1070 arm64 中文输入法排障记录

记录 Bruno（Electron）在统信 UOS 1070 aarch64 上「打不出中文」「候选框不跟随光标」两个问题的完整定位过程与最终修法。两个问题互不相关，分开记录。

- 环境：UOS 1070 / aarch64 / Deepin 桌面 / Wayland 会话（`XDG_SESSION_TYPE=wayland`, `DISPLAY=:1`）
- 输入法：fcitx4（该机器装 fcitx5 会导致输入法整体不可用）
- 应用：Bruno 2.0.0 / Electron 43.8.4 / Chromium 150

---

## 一、结论速览

| 问题 | 根因 | 落点 |
|---|---|---|
| 完全打不出中文 | 合成器没有 `zwp_text_input_v3`，Wayland 原生输入不可用；且入口、GTK 后端、模块探测、残留配置四处都可能让 XWayland 方案失效 | 启动器 `scripts/make-deb.py` + 主进程 `packages/bruno-electron/src/index.js` |
| 候选框钉在窗口下沿 | CodeMirror 5 的隐藏 textarea 被放在 3px×0px 且 `overflow:hidden` 的容器里，Chromium 算不出光标矩形，输入法退回用窗口矩形定位 | 渲染层 `packages/bruno-app/src/utils/codemirror/imeCaret.js` |

---

## 二、问题一：完全打不出中文

### 2.1 现象

点桌面图标启动后无法用中文输入，终端里手动执行 `/opt/Bruno/bruno --ozone-platform=x11` 却可以。

### 2.2 根因（按发现顺序）

1. **Wayland 原生文本输入不可用。** Chromium 的 Wayland IME 依赖合成器实现 `zwp_text_input_v3`，UOS 1070 的合成器没有实现，输入法收不到焦点。必须走 XWayland。
   - 相关代码：`ui/gtk/input_method_context_impl_gtk.cc` 中有 `// Do not enable wayland IME by default.`

2. **入口可能绕过启动器。** 旧快捷方式、dock 固定项、脚本直接调用二进制，都会跳过启动器设置的环境变量。

3. **GDK 后端选错。** 会话中存在 `WAYLAND_DISPLAY` 时，GTK 默认选 Wayland 后端；而 fcitx4 的 `im-fcitx.so` 是 X11-only，在该后端会被丢弃，应用退回没有 CJK 能力的 `gtk-im-context-simple`。

4. **模块探测过窄，探测不到就什么都不导出。** 早期逻辑只认 `/usr/lib/*/gtk-3.0/3.0.0/immodules`，漏掉 Debian/UOS 的 `aarch64-linux-gnu` 三元组目录、`/usr/lib64`、`GTK_IM_MODULE_FILE`。探测失败时启动器不导出 `GTK_IM_MODULE`，GTK 于是用 simple 上下文——这与「终端能打、图标不能打」完全对应，因为终端的 shell 本来就有该变量。

5. **残留的 fcitx5。** 机器上装过 fcitx5（未配置输入法但进程在跑）。它和 fcitx4 注册同一个 XIM 服务名 `fcitx`，谁先启动谁占住；会话里的 `GTK_IM_MODULE=fcitx`（fcitx4 模块）若连的是 fcitx5 守护进程，每个键都会被吞掉。

6. **`launcher.env` 里的残留覆盖。** `~/.config/bruno/launcher.env` 中遗留 `BRUNO_OZONE_PLATFORM=wayland`，把应用钉回原生 Wayland。因为命令行参数优先级更高，终端里显式加 `--ozone-platform=x11` 反而能用，很容易误判成「图标启动被绕过」。

### 2.3 修法

**启动器（`scripts/make-deb.py`）**

- 真实二进制改名 `bruno.bin`，`/opt/Bruno/bruno` 与 `/usr/bin/bruno` 都装成启动器，双路径堵住绕过。
- 无条件以 `--ozone-platform=x11` 启动（命令行显式参数优先）。
- 会话有 `DISPLAY` 时导出 `GDK_BACKEND=x11`。
- 模块探测覆盖三元组目录、`/usr/lib64`、`/usr/lib/gtk-3.0/immodules`、`GTK_IM_MODULE_FILE`、`immodules.cache`，最后用 `find` 兜底；全都落空时仍导出 `xim`。
- 选路优先 fcitx4；仅在 fcitx4 未运行时才用 fcitx5；两者都在跑时日志写警告点名 fcitx5。
- 读取 `launcher.env` 前记录其覆盖项，摘要写入日志；`--ime-info` 输出 `overrides` 与一行中文 `verdict`。
- 提供 `bruno --ime-info` 自检：会话类型、继承变量、在跑的 IME、可用模块、XIM 服务名、最终选择、日志尾部。

**主进程（`packages/bruno-electron/src/index.js`）**

- 启动时检查三件事：`GTK_IM_MODULE` 是否为空、对应 `im-*.so` 是否存在、模块与在跑的守护进程是否匹配。
- 任一命中，就在创建窗口之前带干净环境重入启动器（`BRUNO_IME_RELAUNCH=1` 防递归），随后退出自身。这条不依赖入口，绕不过去。

**运行时逃生口**

```bash
# ~/.config/bruno/launcher.env（shell 语法，改完重启应用即可）
BRUNO_GTK_IM_MODULE=fcitx   # 指定 GTK 输入模块
BRUNO_GDK_BACKEND=wayland   # 覆盖 GDK 后端
BRUNO_OZONE_PLATFORM=wayland
BRUNO_DISABLE_GPU=1         # 仅在候选框定位异常时尝试
BRUNO_IME_NAME=fcitx        # 覆盖 XMODIFIERS 里的服务名
```

日志：`$XDG_RUNTIME_DIR/bruno-launcher.log`，每次启动写入一段 `---` 记录。

---

## 三、问题二：候选框钉在窗口下沿

### 3.1 现象

中文能打出来了，但候选框不跟随光标，固定在窗口下沿；全屏时看不到。加 `--disable-gpu` 无效。

### 3.2 关键判别（一步定位）

> 在同一个应用窗口里，顶部 URL 输入框（原生 `<input>`）打字时候选框**跟随光标**，请求体编辑器（CodeMirror 5）打字时**钉在窗口下沿**。

这一对比直接排除了所有全局因素：ozone 平台、GDK 后端、GPU 合成、IME 前端选路、XIM 与 GTK 模块的差异——因为它们对所有控件一视同仁。差异只能来自控件自身。

### 3.3 根因

Chromium 从**当前聚焦元素在布局树里的盒子**推导 IME 光标矩形。CodeMirror 5 的聚焦元素是一个隐藏 textarea，它被这样摆放：

```js
// node_modules/codemirror/lib/codemirror.js:8248
var te  = elt("textarea", null, null, "position: absolute; bottom: -1em; padding: 0; width: 1px; height: 1em;");
var div = elt("div", [te], null, "overflow: hidden; position: relative; width: 3px; height: 0px;");
```

容器只有 **3px 宽、0px 高、`overflow:hidden`**，textarea 自身又停在 `bottom:-1em`（在容器外面），两者叠加的结果是：这个持有光标的元素被完全裁出可见区域。Chromium 算出空矩形，输入法拿不到位置，于是退回用窗口矩形摆候选窗——窗口下沿就是这么来的。

Chromium 侧的对应实现（`ui/gtk/input_method_context_impl_gtk.cc`）：

- `SetCursorLocation()` 只保存矩形，不下发；
- 真正下发在 `DispatchKeyEvent()`：`caret_bounds -= window->GetBoundsInScreen().OffsetFromOrigin()`（屏幕坐标转窗口坐标），再按 `GetDeviceScaleFactor() / gtk_widget_get_scale_factor(dummy)` 缩放，然后调 `gtk_im_context_set_cursor_location()`；
- 因此**每次按键都会重算并下发**，不存在「更新停滞」的问题。

### 3.4 修法

新增 `packages/bruno-app/src/utils/codemirror/imeCaret.js`，通过 `CodeMirror.defineInitHook` 注册，对所有编辑器实例生效：

- 隐藏输入框的容器改为 `position:absolute; width/height:1em; overflow:visible; pointer-events:none`（脱离文档流，不会把编辑器内容顶下去一行）；
- textarea 改为 `bottom:0`，并用 `color / background / caret-color: transparent` 隐藏，保持行为不变但留下可测量的光标盒；
- 仅在 Linux 生效（`navigator.platform` 判断）。

在 `packages/bruno-app/src/utils/codemirror/setup.js` 里加一行 `require('utils/codemirror/imeCaret')`，尽量减少对上游文件的改动。

### 3.5 临时验证（不重装）

在旧包里用开发者工具（View → Toggle Developer Tools）执行：

```js
document.querySelectorAll('.CodeMirror').forEach(el => {
  const cm = el.CodeMirror; if (!cm) return;
  const i = cm.display.input, w = i.wrapper, te = i.getField();
  Object.assign(w.style, { position: 'absolute', top: '0', left: '0', width: '1em', height: '1em', overflow: 'visible', pointerEvents: 'none' });
  Object.assign(te.style, { bottom: '0', color: 'transparent', background: 'transparent', caretColor: 'transparent' });
});
```

再点编辑器打字，候选框若立刻跟随，即确认根因。

---

## 四、当前生效配置

- 启动器固定 `--ozone-platform=x11`，并在 Wayland 会话下导出 `GDK_BACKEND=x11`
- IME 选路：fcitx4 优先
- `~/.config/bruno/launcher.env`：仅 `BRUNO_GTK_IM_MODULE=fcitx`
- GPU 保持开启（`--disable-gpu` 已证实对候选框定位无效，只是掉帧）
- 自检：`bruno --ime-info`，看 `chosen`、`overrides`、`verdict` 三行

---

## 五、不要重试的路线

以下都已验证无效或方向错误，遇到类似问题可跳过：

| 尝试 | 结论 |
|---|---|
| `--enable-wayland-ime` + 原生 Wayland | 合成器没有 `zwp_text_input_v3`，根本收不到焦点 |
| `--disable-gpu` / 关闭硬件加速 | 对候选框定位无效，只损失帧率 |
| 改 `GTK_IM_MODULE` 在 `xim` 与 `fcitx` 之间来回切 | 两条通路症状完全一致，因为源头是空矩形 |
| 认为是「图标启动绕过了启动器」 | 日志证明未绕过（`parent=startdde` 且 `wrapper=yes`），真凶是 `launcher.env` 残留覆盖 |
| 用 `pgrep -f 'Bruno/bruno'` 读 `/proc/PID/environ` | 变量跨 shell 丢失，读出来是空的，不能作为结论 |

---

## 六、可复用的排查顺序

遇到「某个控件候选框位置不对 / 输入法行为异常」时，按此顺序，通常两步内收敛：

1. **同一窗口里换一个原生 `<input>` 对照。** 如果它跟随光标，说明坐标通路整体正常，问题在该控件聚焦元素的布局盒子上，不必再动 ozone、GPU、GDK。
2. **看 `bruno --ime-info` 的 `overrides` 与 `verdict`。** 残留的覆盖配置会静默推翻所有默认值，且命令行参数会掩盖它，表现为「终端行、图标不行」。
3. 再看输入法前端（XIM / GTK 模块）与合成器协议。

---

## 七、相关提交

```
8f9e2808b fix(linux): give Chromium a real caret box for CodeMirror's hidden input
aa6e5ea82 fix(linux): make launcher.env overrides visible and add a verdict line
110a98aed fix(linux): prefer fcitx4 over fcitx5 when both are present
3e3e911cc fix(linux): also repair a module that belongs to a different daemon
26fa8fe17 fix(linux): re-exec through the launcher when the IME env is unusable
c4a690c13 fix(linux): make the launcher unbypassable and pin GDK to X11
a7320d569 fix(linux): always launch on XWayland, keep compositing on
0c21b437e fix(linux): launch with --disable-gpu so the IME popup follows the caret
```

## 八、产物

- Release：`uos-v2.0.0`
- 资产：`bruno_2.0.0_arm64_uos1070.deb`，108,135,720 B
- sha256：`d9a3cc3906ddb6330b0190b08502bb2fdeaa859f2c7a48df4c8b09cfb4ad342a`
- 构建：GitHub Actions run `46796542066`
- 校验方式：解包 `data.tar.xz` 后确认 `app.asar` 内含 `fixImeCaretBox` / `defineInitHook`，`opt/Bruno/bruno` 为 fcitx4 优先的启动器，`opt/Bruno/bruno.bin` 权限 0755
