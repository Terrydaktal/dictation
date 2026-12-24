#!/usr/bin/env bash
set -euo pipefail

runtime="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export YDOTOOL_SOCKET="${YDOTOOL_SOCKET:-$runtime/.ydotool_socket}"
modifier_state_file="${WAYLAND_MODIFIER_STATE_FILE:-$runtime/wayland_modifier_state.env}"
lock="$runtime/assistant-ydotool-type.lock"
insert_mode="${ASSISTANT_INSERT_MODE:-paste}"
paste_ready_timeout_ms="${ASSISTANT_PASTE_READY_TIMEOUT_MS:-1500}"
paste_ready_retry_ms="${ASSISTANT_PASTE_READY_RETRY_MS:-300}"
paste_ready_poll_s="${ASSISTANT_PASTE_READY_POLL_S:-0.01}"
paste_publish_retries="${ASSISTANT_PASTE_PUBLISH_RETRIES:-2}"
paste_settle_s="${ASSISTANT_PASTE_SETTLE_S:-0.02}"
paste_restore_delay_s="${ASSISTANT_PASTE_RESTORE_DELAY_S:-0.5}"
transient_mime="application/x-assistant-dictation-transient"
paste_trace_id=""
paste_receipt_dir=""
paste_restore_trigger=timeout
if [[ "${ASSISTANT_PASTE_TRACE:-0}" == 1 || -f "$runtime/assistant-desktop-dictation/paste-trace.enabled" ||
	("${ASSISTANT_PASTE_EARLY_RESTORE:-1}" == 1 && -f "$runtime/assistant-desktop-dictation/paste-receipts.available") ]]; then
	IFS= read -r paste_trace_id </proc/sys/kernel/random/uuid || paste_trace_id=""
fi

exec 9>"$lock"
flock -x 9

text=""
IFS= read -r -d '' text || true
[[ -n "$text" ]] || exit 0

ydotool_ready() {
	ydotool key --key-delay 0 29:0 >/dev/null 2>&1
}

ensure_ydotoold() {
	ydotool_ready && return 0
	systemctl --user start ydotool.service >/dev/null 2>&1 ||
		systemctl --user start ydotoold.service >/dev/null 2>&1 ||
		true
	for _ in {1..5}; do
		ydotool_ready && return 0
		sleep 0.05
	done
	printf 'wayland-type-helper: ydotoold is not reachable at %s\n' "$YDOTOOL_SOCKET" >&2
	return 4
}

modifier_held() {
	[[ -f "$modifier_state_file" ]] || return 1
	# shellcheck disable=SC1090
	source "$modifier_state_file"
	[[ "${META:-0}" == 1 || "${SHIFT:-0}" == 1 || "${CTRL:-0}" == 1 || "${ALT:-0}" == 1 ]]
}

ensure_ydotoold
if modifier_held; then
	printf 'wayland-type-helper: refusing to type because a modifier key is currently held\n' >&2
	exit 5
fi

# Release stale key state only after proving the user is not holding a modifier.
ydotool key --key-delay 0 110:0 42:0 54:0 29:0 97:0 56:0 100:0 125:0 126:0 47:0 \
	>/dev/null 2>&1 || true
sleep 0.05

type_pid=""
watch_pid=""
typing_started=0
clipboard_backend=""
clipboard_swapped=0
wl_backup_file=""
wl_had_clipboard=0
expected_sha256=""

now_ms() {
	date +%s%3N
}

compute_sha256() {
	local digest
	digest="$(printf '%s' "$1" | sha256sum)" || return 1
	printf '%s' "${digest%% *}"
}

verify_clipboard_once() {
	local require_transient="$1"
	local types owner read_mime="" actual_sha256=""

	types="$(timeout 0.5s wl-paste --list-types 2>/dev/null || true)"
	[[ -n "$types" ]] || return 1

	# Never allow Ctrl+V while an image offer is still advertised on the clipboard.
	if grep -Eq '^image/' <<<"$types"; then
		return 1
	fi

	if ((require_transient)); then
		grep -Fxq "$transient_mime" <<<"$types" || return 1
		# CopyQ's server offers the same bytes before its provider takes over.
		# A paste straddling that handoff can read an invalidated Wayland offer.
		if grep -Fxq 'application/x-copyq-owner' <<<"$types"; then
			owner="$(timeout 0.5s wl-paste --no-newline --type application/x-copyq-owner 2>/dev/null)" || return 1
			[[ "$owner" == *'<cmd/provideClipboard-'* ]] || return 1
		fi
	fi

	if grep -Fxq 'text/plain;charset=utf-8' <<<"$types"; then
		read_mime='text/plain;charset=utf-8'
	elif grep -Fxq 'text/plain' <<<"$types"; then
		read_mime='text/plain'
	else
		return 1
	fi

	if actual_sha256="$(timeout 0.5s wl-paste --no-newline --type "$read_mime" 2>/dev/null | sha256sum)"; then
		[[ "${actual_sha256%% *}" == "$expected_sha256" ]] && return 0
	fi
	return 1
}

wait_for_clipboard_payload() {
	local require_transient="$1"
	local timeout_ms="$2"
	local deadline_ms

	command -v wl-paste >/dev/null 2>&1 || return 1
	command -v sha256sum >/dev/null 2>&1 || return 1

	deadline_ms=$(($(now_ms) + timeout_ms))
	while true; do
		if modifier_held; then
			printf 'wayland-type-helper: refusing to type because a modifier key is currently held\n' >&2
			return 5
		fi
		if verify_clipboard_once "$require_transient"; then
			return 0
		fi
		if (($(now_ms) >= deadline_ms)); then
			return 1
		fi
		sleep "$paste_ready_poll_s"
	done
}

find_kdotool() {
	local tool
	tool="$(command -v kdotool || true)"
	if [[ -z "$tool" && -x "$HOME/.local/bin/kdotool" ]]; then
		tool="$HOME/.local/bin/kdotool"
	elif [[ -z "$tool" && -x "$HOME/.cargo/bin/kdotool" ]]; then
		tool="$HOME/.cargo/bin/kdotool"
	fi
	printf '%s' "$tool"
}

active_window_class() {
	local focus_tool
	focus_tool="$(find_kdotool)"
	if [[ -n "$focus_tool" ]]; then
		timeout 0.2s "$focus_tool" getactivewindow getwindowclassname 2>/dev/null || true
	fi
}

restore_clipboard() {
	((clipboard_swapped)) || return 0
	clipboard_swapped=0
	case "$clipboard_backend" in
	copyq)
		# Only restore CopyQ item 0 if our transient offer is still active;
		# do not clobber a newer manual copy made during the restore window.
		timeout 1s copyq eval "if (!hasClipboardFormat('${transient_mime}')) { exit(); } if (size() > 0) { var item = getItem(0); var payload = {}; for (var f in item) { if (!f.startsWith('application/x-copyq-') && item[f].length > 0) payload[f] = item[f]; } copy(payload); } else { copy(''); }" >/dev/null 2>&1 || true
		;;
	wl)
		# Only restore if the clipboard still holds our exact transient text.
		if [[ -n "$expected_sha256" ]] && command -v wl-paste >/dev/null 2>&1 && command -v sha256sum >/dev/null 2>&1; then
			if ! verify_clipboard_once 0; then
				return 0
			fi
		fi
		if ((wl_had_clipboard)) && [[ -n "$wl_backup_file" && -f "$wl_backup_file" ]]; then
			wl-copy --type text/plain <"$wl_backup_file" >/dev/null 2>&1 || true
		else
			wl-copy --clear >/dev/null 2>&1 || true
		fi
		;;
	esac
}

arm_paste_receipt() {
	[[ -n "$paste_trace_id" && "$clipboard_backend" == copyq &&
		"${ASSISTANT_PASTE_EARLY_RESTORE:-1}" == 1 ]] || return 0
	local parent="$runtime/assistant-desktop-dictation/paste-receipts"
	if (
		umask 077
		mkdir -p -- "$parent"
	) && mkdir -m 700 -- "$parent/$paste_trace_id"; then
		paste_receipt_dir="$parent/$paste_trace_id"
		: >"$paste_receipt_dir/armed"
	fi
}

wait_to_restore_clipboard() {
	if [[ "$paste_restore_delay_s" =~ ^0+(\.0+)?$ ]]; then
		paste_restore_trigger=disabled
		return 0
	fi
	if [[ -z "$paste_receipt_dir" || ! "$paste_restore_delay_s" =~ ^([0-9]{1,3})(\.([0-9]{1,6}))?$ ]]; then
		sleep "$paste_restore_delay_s"
		return
	fi
	local seconds="${BASH_REMATCH[1]}" fraction="${BASH_REMATCH[3]}000000"
	local stamp="$EPOCHREALTIME" deadline now
	now="${stamp//[.,]/}"
	deadline=$((now + 10#$seconds * 1000000 + 10#${fraction:0:6}))
	while :; do
		if [[ -f "$paste_receipt_dir/delivered" ]]; then
			paste_restore_trigger=transfer-complete
			# Allow editors that request a second text MIME type to finish.
			sleep 0.03
			return
		fi
		stamp="$EPOCHREALTIME"
		now="${stamp//[.,]/}"
		((now < deadline)) || return 0
		sleep 0.01
	done
}

cleanup() {
	if [[ -n "$type_pid" ]]; then
		kill -TERM "$type_pid" 2>/dev/null || true
		wait "$type_pid" 2>/dev/null || true
	fi
	if [[ -n "$watch_pid" ]]; then
		kill -TERM "$watch_pid" 2>/dev/null || true
		wait "$watch_pid" 2>/dev/null || true
	fi
	restore_clipboard
	if [[ -n "$paste_receipt_dir" ]]; then
		rm -rf -- "$paste_receipt_dir"
	fi
	if [[ -n "$wl_backup_file" ]]; then
		rm -f -- "$wl_backup_file"
		wl_backup_file=""
	fi
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

paste_via_clipboard() {
	if modifier_held; then
		printf 'wayland-type-helper: refusing to type because a modifier key is currently held\n' >&2
		return 5
	fi

	if ! command -v wl-paste >/dev/null 2>&1 || ! command -v sha256sum >/dev/null 2>&1; then
		printf 'wayland-type-helper: wl-paste or sha256sum unavailable; falling back to typing\n' >&2
		return 1
	fi

	expected_sha256="$(compute_sha256 "$text")" || return 1

	local verified=0 attempt wait_ms wait_status trace_mime=""
	if [[ -n "$paste_trace_id" ]]; then
		trace_mime="offer['application/x-assistant-dictation-trace-${paste_trace_id}'] = '1';"
	fi
	if command -v copyq >/dev/null 2>&1; then
		for ((attempt = 1; attempt <= paste_publish_retries; attempt++)); do
			if timeout 1s copyq eval "var t = input(); var offer = {'text/plain;charset=utf-8': t, 'text/plain': t, 'UTF8_STRING': t, '${transient_mime}': '1'}; $trace_mime copy(offer);" < <(printf '%s' "$text") >/dev/null 2>&1; then
				clipboard_backend="copyq"
				clipboard_swapped=1
				wait_ms="$paste_ready_timeout_ms"
				if ((attempt < paste_publish_retries && paste_ready_retry_ms < wait_ms)); then
					wait_ms="$paste_ready_retry_ms"
				fi
				wait_status=0
				wait_for_clipboard_payload 1 "$wait_ms" || wait_status=$?
				if ((wait_status == 0)); then
					verified=1
					break
				elif ((wait_status == 5)); then
					return 5
				fi
			else
				break
			fi
		done
		if ((verified == 0 && clipboard_swapped == 1)); then
			printf 'wayland-type-helper: transient clipboard payload was not verified after CopyQ publish; cancelling Ctrl+V\n' >&2
			restore_clipboard
			clipboard_backend=""
		fi
	fi

	if ((verified == 0)) && command -v wl-copy >/dev/null 2>&1; then
		local existing_types=""
		existing_types="$(timeout 0.5s wl-paste --list-types 2>/dev/null || true)"
		if grep -Eq '^image/' <<<"$existing_types"; then
			printf 'wayland-type-helper: refusing wl-copy fallback while clipboard holds an image; falling back to typing\n' >&2
			return 1
		fi
		wl_backup_file="$(mktemp "$runtime/assistant-clip-backup.XXXXXX")"
		if timeout 0.5s wl-paste --no-newline --type text/plain >"$wl_backup_file" 2>/dev/null; then
			wl_had_clipboard=1
		else
			wl_had_clipboard=0
		fi
		if wl-copy --type text/plain < <(printf '%s' "$text") >/dev/null 2>&1; then
			clipboard_backend="wl"
			clipboard_swapped=1
			wait_status=0
			wait_for_clipboard_payload 0 "$paste_ready_timeout_ms" || wait_status=$?
			if ((wait_status == 0)); then
				verified=1
			elif ((wait_status == 5)); then
				return 5
			else
				printf 'wayland-type-helper: clipboard payload was not verified after wl-copy; cancelling Ctrl+V\n' >&2
				restore_clipboard
				clipboard_backend=""
			fi
		else
			return 1
		fi
	fi

	((verified)) || return 1

	if [[ "$paste_settle_s" != "0" ]]; then
		sleep "$paste_settle_s"
	fi

	local target_class shortcut
	local -a paste_keys
	target_class="$(active_window_class)"
	case "${target_class,,}" in
	konsole | org.kde.konsole | kitty | alacritty | wezterm | org.wezfurlong.wezterm | foot | gnome-terminal | gnome-terminal-server | ghostty | com.mitchellh.ghostty)
		shortcut=ctrl_shift_v
		paste_keys=(29:1 42:1 47:1 47:0 42:0 29:0)
		;;
	*)
		shortcut=ctrl_v
		paste_keys=(29:1 47:1 47:0 29:0)
		;;
	esac
	arm_paste_receipt
	if modifier_held; then
		printf 'wayland-type-helper: refusing to type because a modifier key is currently held\n' >&2
		return 5
	fi
	if ! ydotool key --key-delay 0 "${paste_keys[@]}"; then
		printf 'wayland-type-helper: failed to send the paste shortcut\n' >&2
		return 6
	fi

	if [[ "${ASSISTANT_PASTE_TIMING:-0}" == 1 ]]; then
		printf 'paste_shortcut_sent=%s\n' "$EPOCHREALTIME"
		# Record the application class, not the window title, which can contain private text.
		[[ "$target_class" =~ ^[-a-zA-Z0-9_.]{1,128}$ ]] || target_class=unknown
		printf 'paste_target_class=%s\n' "$target_class"
		printf 'paste_clipboard_backend=%s\npaste_shortcut=%s\n' "$clipboard_backend" "$shortcut"
		if [[ -n "$paste_trace_id" ]]; then
			printf 'paste_trace_id=%s\n' "$paste_trace_id"
		fi
	fi
	wait_to_restore_clipboard
	if [[ -n "$paste_trace_id" && "${ASSISTANT_PASTE_TIMING:-0}" == 1 ]]; then
		printf 'clipboard_restore_begin=%s\n' "$EPOCHREALTIME"
	fi
	restore_clipboard
	if [[ "${ASSISTANT_PASTE_TIMING:-0}" == 1 ]]; then
		printf 'clipboard_restore_finished=%s\n' "$EPOCHREALTIME"
		printf 'clipboard_restore_trigger=%s\n' "$paste_restore_trigger"
	fi
	return 0
}

watch_for_modifier() {
	while kill -0 "$type_pid" 2>/dev/null; do
		if modifier_held; then
			printf 'wayland-type-helper: refusing to continue typing because a modifier key was pressed during typing\n' >&2
			kill -TERM "$type_pid" 2>/dev/null || true
			return 5
		fi
		sleep 0.01
	done
	return 0
}

type_chunk() {
	local chunk="$1" delay="$2" hold="$3"
	if modifier_held; then
		if ((typing_started)); then
			printf 'wayland-type-helper: refusing to continue typing because a modifier key was pressed during typing\n' >&2
		else
			printf 'wayland-type-helper: refusing to type because a modifier key is currently held\n' >&2
		fi
		return 5
	fi

	ydotool type --key-delay "$delay" --key-hold "$hold" --file=- < <(printf '%s' "$chunk") &
	type_pid=$!
	typing_started=1
	watch_for_modifier &
	watch_pid=$!

	local type_status=0 watch_status=0
	wait "$type_pid" || type_status=$?
	type_pid=""
	if kill -0 "$watch_pid" 2>/dev/null; then
		kill -TERM "$watch_pid" 2>/dev/null || true
	fi
	wait "$watch_pid" || watch_status=$?
	watch_pid=""

	if ((watch_status == 5)); then
		return 5
	fi
	return "$type_status"
}

if [[ "$insert_mode" == "paste" ]]; then
	paste_status=0
	paste_via_clipboard || paste_status=$?
	if ((paste_status == 0)); then
		exit 0
	elif ((paste_status != 1)); then
		exit "$paste_status"
	fi
	# Fall through to direct ydotool typing when no clipboard provider is available.
fi

# Pace only the opening characters so web editors can process the first input
# before receiving the rest at full speed. Preserve stdin exactly, without a
# dummy key, clipboard operation, or extra newline.
type_chunk "${text:0:3}" 20 10
if ((${#text} > 3)); then
	sleep 0.03
	type_chunk "${text:3}" 0 0
fi
