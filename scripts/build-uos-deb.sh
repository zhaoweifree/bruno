#!/usr/bin/env bash
#
# 构建可在 UOS 1070 (aarch64, glibc 2.28) 上运行的 Bruno deb 安装包。
#
# 关键约束与踩过的坑：
#  1. UOS 1070 的 glibc 是 2.28，任何 ELF 引用 GLIBC_2.29+ 都会启动失败。
#  2. Electron 43 本身的 arm64 二进制最高只用到 GLIBC_2.25，没问题；
#     真正的元凶是 @lydell/node-pty 1.1.0 的 pty.node（GLIBC_2.34）。
#     1.2.0-beta.18 起上游把基线降到 2.28，所以必须升级这个包。
#  3. 不用 electron-builder 的 deb target：它依赖 Linux 版 fpm，
#     在 Windows/macOS 上交叉构建会失败；改用 --linux dir 产出目录，
#     再由 scripts/make-deb.py 组装 deb（纯 Python，跨平台可用）。
#  4. 项目 .npmrc 里的 min-release-age=3 会让依赖解析失败（会拒绝 3 天内
#     新发布的包），构建时必须显式放开。
#
set -euo pipefail
cd "$(dirname "$0")/.."

REGISTRY="${REGISTRY:-https://registry.npmmirror.com}"
PTY_VERSION="1.2.0-beta.18"
VERSION="$(node -p "require('./packages/bruno-electron/package.json').version")"
GLIBC_CEILING="2.28"
APP_DIR="packages/bruno-electron/out/linux-arm64-unpacked"
OUT="dist/bruno_${VERSION}_arm64_uos1070.deb"

PYTHON="${PYTHON:-python3}"
command -v "$PYTHON" >/dev/null || PYTHON=python

NPM_FLAGS=(--registry="$REGISTRY" --replace-registry-host=always --min-release-age=0 --ignore-scripts --no-audit --no-fund)

echo "==> [1/7] 安装依赖"
npm ci "${NPM_FLAGS[@]}"

echo "==> [2/7] 升级 @lydell/node-pty 到 ${PTY_VERSION}（glibc 2.28 基线）"
npm install "@lydell/node-pty@${PTY_VERSION}" --workspace=packages/bruno-electron "${NPM_FLAGS[@]}"

# 交叉构建时 npm 只装宿主平台的可选依赖，需手动补齐 linux-arm64 子包。
if [ "$(uname -s)/$(uname -m)" != "Linux/aarch64" ]; then
  echo "    -> 交叉构建，补齐 linux-arm64 子包"
  TMPD="$(mktemp -d)"
  npm pack "@lydell/node-pty-linux-arm64@${PTY_VERSION}" --pack-destination "$TMPD" >/dev/null
  mkdir -p node_modules/@lydell/node-pty-linux-arm64
  tar -xzf "$TMPD"/*.tgz -C "$TMPD"
  cp -r "$TMPD/package/." node_modules/@lydell/node-pty-linux-arm64/
  rm -rf "$TMPD"
fi

echo "==> [3/7] 生成前端所需的 script-api 清单"
npm run generate:script-api-manifest

echo "==> [4/7] 构建 workspace 包与前端"
npm run build --workspaces --if-present

echo "==> [5/7] 准备 Electron web 资源"
node scripts/prepare-web.js

echo "==> [6/7] 打包 arm64 安装目录"
export ELECTRON_MIRROR="${ELECTRON_MIRROR:-https://npmmirror.com/mirrors/electron/}"
rm -rf "$APP_DIR"
(cd packages/bruno-electron && npx electron-builder --linux dir --arm64 \
  --config electron-builder-config.js -c.npmRebuild=false)

echo "==> [7/7] glibc 基线自检 + 组装 deb"
"$PYTHON" scripts/check-glibc-baseline.py "$APP_DIR" --max "$GLIBC_CEILING" \
  || { echo "!! 产物超出 glibc ${GLIBC_CEILING}，已中止"; exit 1; }

"$PYTHON" scripts/make-deb.py --app-dir "$APP_DIR" --version "$VERSION" \
  --arch arm64 --output "$OUT"

echo
echo "完成: $OUT"
echo "安装: sudo dpkg -i $OUT"
echo "若提示依赖缺失: sudo apt --fix-broken install"
