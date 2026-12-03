# A10 Mini V4 input devices (a test fixture)

`input.txt`: an A10 Mini V4's `/proc/bus/input/devices` and `/proc/bus/input/handlers`, byte for byte. Read by
`tests/behaviour/test_diag_shell.py` (`parse_input_devices` on real input).
No addresses or names in it.
