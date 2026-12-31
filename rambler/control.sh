#!/usr/bin/env bash

# Send one command without starting a daemon or opening a microphone.
rambler_command() {
	local sock_path="$1" cmd="$2"
	if [[ ! -S "$sock_path" ]]; then
		return 1
	fi
	if command -v socat >/dev/null 2>&1; then
		printf '%s\n' "$cmd" | socat -t 2 -T 5 - "UNIX-CONNECT:$sock_path" 2>/dev/null
		return $?
	fi
	python3 -c '
import socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(5.0)
s.connect(sys.argv[1])
s.sendall((sys.argv[2] + "\n").encode())
sys.stdout.write(s.recv(256).decode("utf-8", errors="replace"))
' "$sock_path" "$cmd" 2>/dev/null
}
