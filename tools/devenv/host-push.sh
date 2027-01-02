# Sourced by tools/dev: tools/push.py in the container, on the computer's own network (the device, or an emulator's
# port on 127.0.0.1), with the SSH key or agent the caller gave.
DEV_ARGS="${DEV_ARGS:-} --network host -e PP_PUSH_HOST -e PP_PUSH_PASSWORD"
_want=
for _a in "$@"; do
	case $_want$_a in
	--key) _want=key: ; continue ;;
	key:*) _key=$_a ;;
	--key=*) _key=${_a#--key=} ;;
	*) continue ;;
	esac
	_want=
	[ -f "$_key" ] || dev_die "--key $_key: no such file"
	_dir=$(CDPATH='' cd -- "$(dirname -- "$_key")" && pwd -P)
	_key=$_dir/$(basename -- "$_key")
	case $_key in *[[:space:]]*) dev_die "--key needs a path without spaces" ;; esac
	DEV_ARGS="$DEV_ARGS -v $_key:/run/pp-push-key:ro"
	set -- "$@" --key /run/pp-push-key
done
if [ -n "$DEV_MAC" ]; then
	# The container's 127.0.0.1 is Docker's virtual machine; the agent has a socket of its own in there.
	DEV_ARGS="$DEV_ARGS -e PP_PUSH_LOCALHOST=host.docker.internal"
	[ -n "${_key:-}" ] || [ -z "${SSH_AUTH_SOCK:-}" ] ||
		DEV_ARGS="$DEV_ARGS -v /run/host-services/ssh-auth.sock:/run/pp-push-agent -e SSH_AUTH_SOCK=/run/pp-push-agent"
elif [ -z "${_key:-}" ] && [ -S "${SSH_AUTH_SOCK:-}" ]; then
	DEV_ARGS="$DEV_ARGS -v $SSH_AUTH_SOCK:/run/pp-push-agent -e SSH_AUTH_SOCK=/run/pp-push-agent"
fi
dev_ready
dev_run python3 -I tools/push.py "$@"
