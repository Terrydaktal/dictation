#!/usr/bin/env bash
set -euo pipefail
umask 077

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
runtime_root="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/assistant-desktop-dictation"
state_root="${XDG_STATE_HOME:-$HOME/.local/state}/assistant-desktop-dictation"
queue_dir="$state_root/queue"
worker_lock="$runtime_root/worker.lock"
wakeup_fifo="$runtime_root/worker-wakeup.fifo"

if [[ "${1:-}" == "--background" ]]; then
	nohup "$script_dir/queue-worker.sh" </dev/null 8>&- 9>&- &
	exit 0
fi

mkdir -p "$queue_dir" "$runtime_root"
chmod 700 -- "$queue_dir"
# Never retain the recorder lock, even when invoked by an older toggle process.
exec 8>&-
if [[ ! -p "$wakeup_fifo" ]]; then
	mkfifo -m 600 "$wakeup_fifo" 2>/dev/null || [[ -p "$wakeup_fifo" ]]
fi
exec 7<>"$wakeup_fifo"
exec 9>"$worker_lock"
if ! flock -n 9; then
	printf 'wake\n' >&7
	exit 0
fi

export UV_CACHE_DIR="${UV_CACHE_DIR:-/data/.cache/uv}"
exec uv run --project "$script_dir/.." python "$script_dir/transcribe-and-type.py" \
	--queue "$queue_dir" "$runtime_root/current-audio-path" 7
