#!/usr/bin/env bash
set -euo pipefail
umask 077

script_path="${BASH_SOURCE[0]}"
if [[ "$script_path" != /* || -L "$script_path" ]]; then
	script_path="$(readlink -f -- "$script_path")"
fi
script_dir="${script_path%/*}"
runtime_root="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/assistant-desktop-dictation"
rambler_runtime="${runtime_root%/*}/rambler-desktop-dictation"
state_root="${XDG_STATE_HOME:-$HOME/.local/state}/assistant-desktop-dictation"
queue_dir="$state_root/queue"
rambler_pending_dir="${XDG_STATE_HOME:-$HOME/.local/state}/rambler-desktop-dictation/pending"
pid_file="$runtime_root/recorder.pid"
current_file="$runtime_root/current-audio-path"
recording_started_file="$runtime_root/current-recording-started-ms"
recorder_backend_file="$runtime_root/recorder-backend"
recorder_health_pid_file="$runtime_root/recorder-health.pid"
recorder_action_lock_file="$runtime_root/recorder-action.lock"
log_file="$state_root/dictation.log"
toggle_lock="$runtime_root/toggle.lock"
pipewire_health_delay_s="${ASSISTANT_PIPEWIRE_HEALTH_DELAY_S:-0.75}"
pipewire_startup_timeout_ms="${ASSISTANT_PIPEWIRE_STARTUP_TIMEOUT_MS:-3000}"
configured_alsa_device="${ASSISTANT_ALSA_DEVICE:-}"
recording_tail_ms="${ASSISTANT_RECORDING_TAIL_MS:-220}"
recording_ready_cue="${ASSISTANT_RECORDING_READY_CUE:-1}"
destination="whisper"
case "${1:-}" in
"") ;;
--stop-for-rambler) destination="rambler" ;;
--cancel) destination="cancelled" ;;
*) exit 2 ;;
esac

if [[ ! -d "$queue_dir" || ! -d "$runtime_root" || ! -d "$rambler_runtime" ]]; then
	mkdir -p "$queue_dir" "$runtime_root" "$rambler_runtime"
fi
chmod 700 -- "$queue_dir"
# Minus and Cancel already hold the Rambler lock. Plus must acquire it
# first too, so it cannot race a minus press that is starting the daemon.
if [[ "$destination" == whisper ]]; then
	exec 8>"$rambler_runtime/toggle.lock"
	flock -x 8
fi
exec 9>"$toggle_lock"
flock -x 9
exec 8>&-

log() {
	local now="$EPOCHREALTIME"
	printf '%(%Y-%m-%d %H:%M:%S)T.%s - %s\n' "${now%[.,]*}" "${now: -6:3}" "$*" >>"$log_file"
}

start_worker() {
	nohup "$script_dir/queue-worker.sh" >>"$log_file" 2>&1 8>&- 9>&- &
}

wav_bytes() {
	stat -c %s -- "$1" 2>/dev/null || printf '0\n'
}

find_direct_alsa_device() {
	local device listing status
	if [[ -n "$configured_alsa_device" ]]; then
		if [[ "$configured_alsa_device" == *:* ]]; then
			printf '%s\n' "$configured_alsa_device"
		else
			printf 'plughw:%s\n' "$configured_alsa_device"
		fi
		return 0
	fi

	if ! command -v arecord >/dev/null 2>&1; then
		log "ERROR: direct ALSA fallback unavailable: arecord is not in the recorder's PATH"
		return 1
	fi

	if listing="$(LC_ALL=C timeout 2s arecord -l 2>&1)"; then
		:
	else
		status=$?
		log "ERROR: ALSA capture-device lookup failed status=$status: ${listing//$'\n'/; }"
		return 1
	fi
	device="$(awk '
        tolower($0) ~ /yeti stereo microphone/ {
            match($0, /^card [0-9]+/)
            card = substr($0, RSTART + 5, RLENGTH - 5)
            match($0, /device [0-9]+/)
            subdevice = substr($0, RSTART + 7, RLENGTH - 7)
            if (card != "" && subdevice != "") {
                print "plughw:" card "," subdevice
                exit
            }
        }
    ' <<<"$listing")"
	if [[ -n "$device" ]]; then
		printf '%s\n' "$device"
		return 0
	fi

	device="$(awk '
        match($0, /^card [0-9]+/) {
            card = substr($0, RSTART + 5, RLENGTH - 5)
            match($0, /device [0-9]+/)
            subdevice = substr($0, RSTART + 7, RLENGTH - 7)
            if (card != "" && subdevice != "") {
                print "plughw:" card "," subdevice
                exit
            }
        }
    ' <<<"$listing")"
	if [[ -z "$device" ]]; then
		log "ERROR: ALSA reported no capture devices: ${listing//$'\n'/; }"
		return 1
	fi
	printf '%s\n' "$device"
}

stop_recorder() {
	local pid="$1"
	local description="$2"
	local stop_at_ms="${3:-0}"
	local remaining
	local status=2
	if ! kill -0 "$pid" 2>/dev/null; then
		return 0
	fi

	log "Stopping $description recorder pid=$pid"
	if command -v python3 >/dev/null 2>&1; then
		status=0
		python3 -S "$script_dir/stop-recorder.py" "$pid" "$stop_at_ms" >>"$log_file" 2>&1 || status=$?
	fi
	if ((status != 2)); then
		return "$status"
	fi

	# Compatibility fallback for systems without pidfd support.
	remaining=$((stop_at_ms - $(date '+%s%3N')))
	if ((remaining > 0)); then
		sleep "$(printf '%d.%03d' $((remaining / 1000)) $((remaining % 1000)))"
	fi
	kill -INT "$pid" 2>/dev/null || true
	for _ in {1..40}; do
		kill -0 "$pid" 2>/dev/null || return 0
		sleep 0.05
	done
	log "Recorder did not stop after 2 seconds; terminating pid=$pid"
	kill -TERM "$pid" 2>/dev/null || true
	for _ in {1..40}; do
		kill -0 "$pid" 2>/dev/null || return 0
		sleep 0.05
	done
	return 1
}

launch_direct_alsa() {
	local audio_file="$1"
	local device
	device="$(find_direct_alsa_device || true)"
	if [[ -z "$device" ]]; then
		log "ERROR: no direct ALSA capture device found"
		return 1
	fi

	arecord -D "$device" -f S16_LE -r 16000 -c 1 "$audio_file" >>"$log_file" 2>&1 8>&- 9>&- &
	started_recorder_pid=$!
	started_recorder_backend="alsa:$device"
}

fallback_to_direct_alsa_locked() {
	local audio_file="$1"
	local pipewire_pid="$2"
	local current_backend

	[[ -f "$current_file" ]] || return 1
	[[ "$(<"$current_file")" == "$audio_file" ]] || return 1
	current_backend="$(<"$recorder_backend_file")"
	[[ "$current_backend" == "pipewire" ]] || return 1

	# Samples may arrive while the health checker waits for the action lock.
	if (($(wav_bytes "$audio_file") > 44)); then
		log "PipeWire produced audio before fallback; keeping recording file=$audio_file"
		return 0
	fi
	if ! stop_recorder "$pipewire_pid" "PipeWire"; then
		log "ERROR: PipeWire has not exited; keeping the recording instead of switching to ALSA file=$audio_file"
		return 1
	fi
	if (($(wav_bytes "$audio_file") > 44)); then
		printf '%s\n' "pipewire-finalized" >"$recorder_backend_file"
		log "WARNING: PipeWire flushed audio during shutdown; preserving it instead of overwriting with ALSA file=$audio_file"
		return 1
	fi
	if ! launch_direct_alsa "$audio_file"; then
		log "ERROR: PipeWire capture failed and direct ALSA fallback could not start"
		return 1
	fi

	printf '%s\n' "$started_recorder_pid" >"$pid_file"
	printf '%s\n' "$started_recorder_backend" >"$recorder_backend_file"
	log "Using direct ALSA fallback pid=$started_recorder_pid device=${started_recorder_backend#alsa:} file=$audio_file"
}

fallback_to_direct_alsa() {
	local status
	exec 8>"$recorder_action_lock_file"
	flock -x 8
	fallback_to_direct_alsa_locked "$@"
	status=$?
	exec 8>&-
	return "$status"
}

monitor_pipewire_startup() {
	local audio_file="$1"
	local pipewire_pid="$2"
	local bytes current_backend started_ms elapsed_ms
	local waiting_logged=false
	started_ms="$(date '+%s%3N')"

	sleep "$pipewire_health_delay_s"
	while true; do
		[[ -f "$current_file" && -f "$recorder_backend_file" ]] || return 0
		[[ "$(<"$current_file")" == "$audio_file" ]] || return 0
		current_backend="$(<"$recorder_backend_file")"
		[[ "$current_backend" == "pipewire" ]] || return 0

		bytes="$(wav_bytes "$audio_file")"
		elapsed_ms=$(($(date '+%s%3N') - started_ms))
		if ! kill -0 "$pipewire_pid" 2>/dev/null; then
			break
		fi
		if ((bytes > 44)); then
			log "PipeWire capture health check passed bytes=$bytes startup_check_ms=$elapsed_ms file=$audio_file"
			return 0
		fi
		if ((elapsed_ms >= pipewire_startup_timeout_ms)); then
			break
		fi
		if [[ "$waiting_logged" == false ]]; then
			log "PipeWire still starting; waiting for WAV samples (startup timeout ${pipewire_startup_timeout_ms}ms) file=$audio_file"
			waiting_logged=true
		fi
		sleep 0.1
	done

	log "WARNING: PipeWire capture health check failed pid=$pipewire_pid bytes=$bytes after_ms=$elapsed_ms; trying direct ALSA"
	fallback_to_direct_alsa "$audio_file" "$pipewire_pid" || true
}

write_recording_metadata() {
	local audio_file="$1"
	local recording_started_ms="$2"
	local stop_requested_ms="$3"
	local recording_ready_ms="$4"
	local metadata_file metadata_tmp recording_duration_ms stop_finalize_ms

	metadata_file="${audio_file%.wav}.json"
	metadata_tmp="${metadata_file}.tmp.$$"
	recording_duration_ms=-1
	stop_finalize_ms=-1
	if ((recording_started_ms >= 0 && stop_requested_ms >= 0)); then
		recording_duration_ms=$((stop_requested_ms - recording_started_ms))
	fi
	if ((stop_requested_ms >= 0)); then
		stop_finalize_ms=$((recording_ready_ms - stop_requested_ms))
	fi

	if ! {
		printf '{\n'
		printf '  "recording_started_at_ms": %s,\n' "$recording_started_ms"
		printf '  "stop_requested_at_ms": %s,\n' "$stop_requested_ms"
		printf '  "recording_ready_at_ms": %s,\n' "$recording_ready_ms"
		printf '  "recording_duration_ms": %s,\n' "$recording_duration_ms"
		printf '  "stop_finalize_ms": %s\n' "$stop_finalize_ms"
		printf '}\n'
	} >"$metadata_tmp" || ! mv -f -- "$metadata_tmp" "$metadata_file"; then
		log "WARNING: could not persist recording metadata file=$metadata_file"
		/usr/bin/rm -f -- "$metadata_tmp"
	fi
}

stop_recording() {
	local pid audio_file recorder_backend recording_started_ms stop_requested_ms recording_ready_ms audio_bytes
	local handed_off=""
	local stop_at_ms=0
	local queued=false
	local interrupted=false
	stop_requested_ms="$(date '+%s%3N')"
	exec 8>"$recorder_action_lock_file"
	flock -x 8
	pid="$(<"$pid_file")"
	audio_file="$(<"$current_file")"
	recorder_backend="unknown"
	if [[ -f "$recorder_backend_file" ]]; then
		recorder_backend="$(<"$recorder_backend_file")"
	fi
	recording_started_ms=-1
	if [[ -f "$recording_started_file" ]]; then
		recording_started_ms="$(<"$recording_started_file")"
	fi
	if [[ -f "$recorder_health_pid_file" ]]; then
		kill "$(<"$recorder_health_pid_file")" 2>/dev/null || true
	fi
	if [[ ! "$recording_tail_ms" =~ ^(0|[1-9][0-9]{0,3})$ ]] || ((recording_tail_ms > 1000)); then
		log "WARNING: invalid ASSISTANT_RECORDING_TAIL_MS='$recording_tail_ms'; using 220ms"
		recording_tail_ms=220
	fi
	if [[ "$destination" != cancelled ]] && ((recording_tail_ms > 0 && $(wav_bytes "$audio_file") > 44)); then
		stop_at_ms=$((stop_requested_ms + recording_tail_ms))
	fi
	if [[ "$recorder_backend" == pipewire-finalized ]]; then
		# The fallback monitor already stopped it and observed the final flush.
		recorder_backend=pipewire
	elif ! kill -0 "$pid" 2>/dev/null; then
		interrupted=true
	elif ! stop_recorder "$pid" "$recorder_backend" "$stop_at_ms"; then
		log "ERROR: recorder has not exited; not queueing an unfinished WAV pid=$pid file=$audio_file"
		exec 8>&-
		return 1
	fi

	audio_bytes="$(wav_bytes "$audio_file")"
	if [[ "$destination" == cancelled ]]; then
		# Make it ineligible for retries even if archiving fails or is interrupted.
		local cancelled="${audio_file%.wav}.cancelled"
		if [[ -f "$audio_file" ]]; then
			mv -T -- "$audio_file" "$cancelled"
			if ! python3 "$script_dir/../recording_history.py" --cancel-whisper "$cancelled" 2>>"$log_file"; then
				log "WARNING: could not archive cancelled recording file=$cancelled"
			fi
		fi
		/usr/bin/rm -f -- "${audio_file%.wav}.json"
		log "Cancelled recording backend=$recorder_backend file=$audio_file"
	elif [[ "$interrupted" == true ]] && ((audio_bytes > 44)); then
		# Leave the WAV unpublished (no JSON); the worker will repair and archive it.
		log "WARNING: recorder exited before stop; recovering without upload file=$audio_file"
		queued=true
	elif ((audio_bytes > 44)); then
		if [[ "$destination" == "rambler" ]]; then
			handed_off="$rambler_pending_dir/${audio_file##*/}"
			# The Whisper worker must never see the WAV as complete in its own queue.
			if ! mv -T -- "$audio_file" "$handed_off"; then
				log "ERROR: Rambler handoff failed; kept recording at $audio_file"
				exec 8>&-
				return 1
			fi
			log "Handed off completed recording to Rambler backend=$recorder_backend file=$handed_off bytes=$audio_bytes"
		else
			recording_ready_ms="$(date '+%s%3N')"
			write_recording_metadata \
				"$audio_file" "$recording_started_ms" "$stop_requested_ms" "$recording_ready_ms"
			log "Queued completed recording backend=$recorder_backend file=$audio_file bytes=$audio_bytes"
			queued=true
		fi
	else
		log "ERROR: discarding invalid recording backend=$recorder_backend file=$audio_file bytes=$audio_bytes (WAV header only or empty)"
		/usr/bin/rm -f -- "$audio_file" "${audio_file%.wav}.json"
	fi
	# Publish completion only after the recorder and metadata are finalized.
	/usr/bin/rm -f "$pid_file" "$current_file" "$recording_started_file" \
		"$recorder_backend_file" "$recorder_health_pid_file"
	exec 8>&-
	if [[ -n "$handed_off" ]]; then
		printf '%s\n' "$handed_off"
	elif [[ "$queued" == true ]]; then
		start_worker
	fi
}

start_recording() {
	local audio_file pid recorder_backend recording_started_ms
	local pipewire_latency_ms="${ASSISTANT_PIPEWIRE_LATENCY_MS:-10}"
	local -a pipewire_latency_args=()
	# Use a single Bash clock read instead of forking date twice before capture.
	local now="$EPOCHREALTIME" stamp
	printf -v stamp '%(%Y%m%d-%H%M%S)T' "${now%[.,]*}"
	audio_file="$queue_dir/recording-$stamp-${now: -6}000.wav"
	recording_started_ms="${now%[.,]*}${now: -6:3}"
	printf '%s\n' "$audio_file" >"$current_file"

	if command -v pw-record >/dev/null 2>&1; then
		if [[ ! "$pipewire_latency_ms" =~ ^(0|[1-9][0-9]{0,3})$ ]] || ((pipewire_latency_ms > 1000)); then
			log "WARNING: invalid ASSISTANT_PIPEWIRE_LATENCY_MS='$pipewire_latency_ms' (expected 0-1000); using 10ms"
			pipewire_latency_ms=10
		fi
		# Request smaller stream buffers without pinning the global graph quantum.
		# Zero restores PipeWire's automatic buffering for troubleshooting.
		if ((pipewire_latency_ms > 0)); then
			pipewire_latency_args=(--latency "${pipewire_latency_ms}ms")
		fi
		pw-record "${pipewire_latency_args[@]}" --container wav --format s16 --rate 16000 --channels 1 "$audio_file" \
			>>"$log_file" 2>&1 8>&- 9>&- &
		pid=$!
		recorder_backend="pipewire"
		log "PipeWire capture requested latency_ms=$pipewire_latency_ms (0=automatic) rate=16000 channels=1 format=s16"
	elif command -v arecord >/dev/null 2>&1; then
		if ! launch_direct_alsa "$audio_file"; then
			log "ERROR: no supported recorder found (pw-record or direct ALSA arecord)"
			exit 1
		fi
		pid="$started_recorder_pid"
		recorder_backend="$started_recorder_backend"
	elif command -v parec >/dev/null 2>&1; then
		parec --file-format=wav --format=s16le --rate=16000 --channels=1 \
			--device=@DEFAULT_SOURCE@ "$audio_file" >>"$log_file" 2>&1 8>&- 9>&- &
		pid=$!
		recorder_backend="parec"
	else
		log "ERROR: no supported recorder found (pw-record, arecord, or parec)"
		exit 1
	fi
	if [[ "$recorder_backend" == "pipewire" ]]; then
		printf '%s\n' "$pid" >"$recorder_health_pid_file"
	fi
	printf '%s\n' "$pid" >"$pid_file"
	printf '%s\n' "$recording_started_ms" >"$recording_started_file"
	printf '%s\n' "$recorder_backend" >"$recorder_backend_file"
	log "Started recording backend=$recorder_backend pid=$pid file=$audio_file"
	if [[ "$recorder_backend" == "pipewire" ]]; then
		monitor_pipewire_startup "$audio_file" "$pid" >/dev/null 2>&1 8>&- 9>&- &
		printf '%s\n' "$!" >"$recorder_health_pid_file"
	fi
	if [[ "$recording_ready_cue" == 1 ]] && command -v python3 >/dev/null; then
		python3 -S "$script_dir/recording-ready.py" "$audio_file" "$current_file" "$recording_started_ms" \
			>>"$log_file" 2>&1 8>&- 9>&- &
	fi
	start_worker
}

if [[ -f "$pid_file" && -f "$current_file" ]]; then
	if [[ "$destination" == "rambler" ]]; then
		mkdir -p -- "$rambler_pending_dir"
	fi
	stop_recording
elif [[ "$destination" == "rambler" ]]; then
	exit 3 # No active Whisper capture. Let the minus shortcut toggle Rambler normally.
elif [[ "$destination" == cancelled ]]; then
	exit 0
else
	if [[ -S "$rambler_runtime/control.sock" ]]; then
		# shellcheck source=rambler/control.sh
		source "$script_dir/../rambler/control.sh"
		if reply="$(rambler_command "$rambler_runtime/control.sock" stop-for-whisper)"; then
			case "$reply" in
			handed-off) exit 0 ;;
			idle) ;;
			unknown)
				# A daemon started before the handoff update still understands status.
				if [[ "$(rambler_command "$rambler_runtime/control.sock" status)" != idle ]]; then
					log "ERROR: old Rambler daemon is busy; finish that recording with minus"
					exit 1
				fi
				;;
			*)
				log "ERROR: unexpected Rambler handoff reply: $reply"
				exit 1
				;;
			esac
		elif ! flock -n "$rambler_runtime/daemon.lock" true; then
			# A dead daemon may leave its socket behind. Never open a second
			# microphone if the daemon is still running but didn't answer.
			log "ERROR: no reply from Rambler during Whisper handoff"
			exit 1
		fi
	fi
	if [[ -e "$pid_file" || -e "$current_file" || -e "$recording_started_file" ||
		-e "$recorder_backend_file" || -e "$recorder_health_pid_file" ]]; then
		/usr/bin/rm -f "$pid_file" "$current_file" "$recording_started_file" \
			"$recorder_backend_file" "$recorder_health_pid_file"
	fi
	start_recording
fi
