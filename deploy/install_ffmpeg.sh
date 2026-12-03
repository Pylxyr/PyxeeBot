#!/usr/bin/env bash
# Installs the newest *release-branch* static ffmpeg build (BtbN/FFmpeg-Builds) into
# ${PREFIX:-/usr/local}/bin, replacing whatever the distro ships.
#
# Why not `apt install ffmpeg`: the bot's playback depends on ffmpeg behaving, and the distro
# version is whatever the OS froze. Measured with the bot's real input flags, ffmpeg 8.0.x (which
# Ubuntu 26.04 ships) stalls ~1.9 s at the start of every stream and 9.1 refused an option the bot
# used to pass. Release-branch builds track the fixes. Used by deploy/_common.sh and by CI.
#
# Integrity: the tarball is verified against the SHA-256 list published in the same release. That
# catches truncated/corrupt downloads, but it is not an independent signature -- the same account
# publishes both. The install is root-owned in /usr/local/bin, like the pinned Deno binary.
#
# Usage: deploy/install_ffmpeg.sh            (installs the latest release branch)
#        FFMPEG_SERIES=n9.1 deploy/install_ffmpeg.sh   (pin a series)
#        PREFIX=$HOME/.local deploy/install_ffmpeg.sh  (no root needed)
set -euo pipefail

PREFIX="${PREFIX:-/usr/local}"
BASE_URL="https://github.com/BtbN/FFmpeg-Builds/releases/latest/download"

case "$(uname -m)" in
  x86_64|amd64) arch="linux64" ;;
  aarch64|arm64) arch="linuxarm64" ;;
  *) echo "install_ffmpeg: unsupported CPU '$(uname -m)'" >&2; exit 1 ;;
esac

tmp="$(mktemp -d)"
trap 'rm -rf "${tmp}"' EXIT

curl -fsSL --retry 3 -o "${tmp}/checksums.sha256" "${BASE_URL}/checksums.sha256"

# Release-branch assets look like ffmpeg-n9.1-latest-linux64-gpl-9.1.tar.xz ("master" builds
# are rolling snapshots and are deliberately skipped).
if [[ -n "${FFMPEG_SERIES:-}" ]]; then
  pattern="^ffmpeg-${FFMPEG_SERIES}-latest-${arch}-gpl-[0-9.]+\\.tar\\.xz$"
else
  pattern="^ffmpeg-n[0-9.]+-latest-${arch}-gpl-[0-9.]+\\.tar\\.xz$"
fi
asset="$(awk '{print $2}' "${tmp}/checksums.sha256" | awk -v p="${pattern}" '$0 ~ p' | sort -V | tail -n 1)"
if [[ -z "${asset}" ]]; then
  echo "install_ffmpeg: no release-branch build found for ${arch} (pattern ${pattern})" >&2
  exit 1
fi
expected="$(awk -v a="${asset}" '$2 == a {print $1}' "${tmp}/checksums.sha256")"

# Idempotent: CI deploys run this on every push, so don't re-download 64 MB for the same build.
stamp="${PREFIX}/share/install_ffmpeg.sha256"
if [[ -x "${PREFIX}/bin/ffmpeg" && -f "${stamp}" && "$(cat "${stamp}")" == "${expected}" ]]; then
  echo "install_ffmpeg: ${asset} is already installed; nothing to do."
  exit 0
fi

echo "install_ffmpeg: downloading ${asset}"
curl -fsSL --retry 3 -o "${tmp}/${asset}" "${BASE_URL}/${asset}"
echo "${expected}  ${tmp}/${asset}" | sha256sum -c --status - || {
  echo "install_ffmpeg: checksum mismatch for ${asset}" >&2
  exit 1
}

tar -xJf "${tmp}/${asset}" -C "${tmp}" --strip-components=2 --wildcards '*/bin/ffmpeg' '*/bin/ffprobe'

sudo=""
if [[ ! -w "${PREFIX}/bin" ]] 2>/dev/null && [[ "$(id -u)" -ne 0 ]]; then sudo="sudo"; fi
${sudo} mkdir -p "${PREFIX}/bin"
${sudo} install -m 0755 "${tmp}/ffmpeg" "${tmp}/ffprobe" "${PREFIX}/bin/"
${sudo} mkdir -p "${PREFIX}/share"
echo "${expected}" | ${sudo} tee "${stamp}" >/dev/null

# The bot only works if this is the ffmpeg that wins on PATH; say so if it isn't.
installed="$("${PREFIX}/bin/ffmpeg" -version | awk 'NR==1 {print $3}')"
echo "install_ffmpeg: installed ffmpeg ${installed} to ${PREFIX}/bin"
first="$(command -v ffmpeg || true)"
if [[ -n "${first}" && "${first}" != "${PREFIX}/bin/ffmpeg" ]]; then
  echo "install_ffmpeg: WARNING: 'ffmpeg' on PATH is ${first}, which shadows ${PREFIX}/bin/ffmpeg" >&2
fi
