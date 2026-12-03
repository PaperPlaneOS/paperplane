# The A10 Mini V4's device hooks: code for what no fact in device.json can say. Only pp_dev_* function
# definitions; the builder refuses anything else at the top level and installs this file as
# /lib/paperplane/device-hooks.sh. common.sh device_facts sources it after the facts, once per process, never on
# the way to a frontend's first frame; shared code calls a hook only if `command -v` finds it. Everything common.sh
# defines ($SYS, $RUN_DIR, $BUSYBOX, kmsg, read_first_line, is_uint) is there when these run.

# shutdown.sh test_registers, in reboot-test mode only (reboottest running): SoC registers through BusyBox devmem,
# reads only. Never the dwc2 block at 0xff300000: with its power domain off, a
# read there hangs the bus. The RK817's registers are not read: Linux 7.2's rk8xx MFD driver has no debug file for
# them (drivers/mfd/rk8xx-core.c, rk8xx-i2c.c), so the hook says so.
# Never an SD host either (0xff370000 and 0xff380000, 0x4000 each: px30.dtsi): a host is runtime-suspended 50 ms
# after its last request and its bus clock is then off (dw_mmc-rockchip.c, dw_mci_runtime_suspend), and here,
# with GAMES unmounted, the boot card's host is idle, so a read of its registers likely hangs the bus.
pp_dev_test_registers() {
    local a out SOC_REGS
    SOC_REGS='0xff140180 0xff010000 0xff050000 0xff2b00c0 0xff000020'
    printf 'test mode only\n'
    printf 'rk817: not read on Linux 7.2 (no debug file)\n'
    for a in $SOC_REGS; do
        case $a in
            0xff30[0-3]*) printf 'devmem %s refused (dwc2)\n' "$a"; continue ;;
            0xff3[78][0-3]*) printf 'devmem %s refused (SD host)\n' "$a"; continue ;;
        esac
        out=$("$BUSYBOX" devmem "$a" 32 2>&1)
        printf 'devmem %s=%s rc=%s\n' "$a" "${out:-?}" "$?"
    done
}

# reboottest read_reset_reason: how this boot started, from the kernel itself. Sets BOOT_MODE and
# GLB_RST_ST. /sys/kernel/boot_mode is the reboot-mode magic the previous kernel left in the PMU GRF
# (reboot-mode.c boot_mode_parse): "normal" after a warm reboot, "coldboot" with none. GLB_RST_ST is the
# CRU's, read through BusyBox devmem, bounded: the read runs in the background and is given 1 s.
pp_dev_reset_reason() {
    local n
    read_first_line "$SYS/kernel/boot_mode"
    BOOT_MODE=${LINE:-?}
    GLB_RST_ST=?
    rm -f "$RUN_DIR/reboottest.rst" "$RUN_DIR/reboottest.rst.tmp"
    ( "$BUSYBOX" devmem 0xff2b00b4 32 >"$RUN_DIR/reboottest.rst.tmp" 2>&1
      mv -f "$RUN_DIR/reboottest.rst.tmp" "$RUN_DIR/reboottest.rst" ) </dev/null >/dev/null 2>&1 &
    n=0
    while [ ! -e "$RUN_DIR/reboottest.rst" ] && [ "$n" -lt 20 ]; do sleep 0.05; n=$(( n + 1 )); done
    if [ -e "$RUN_DIR/reboottest.rst" ]; then
        read_first_line "$RUN_DIR/reboottest.rst"
        case $LINE in 0x[0-9a-fA-F]*) GLB_RST_ST=$LINE ;; *) GLB_RST_ST=failed ;; esac
    else
        GLB_RST_ST=no_answer
    fi
}

# reboottest read_pmic: the PMIC's on and off source registers as this kernel printed them
# (rk808.c, its "source: on=" line), from the kernel log. Sets PMIC (spaces removed), or
# leaves it empty. Their bits are not decoded in any source here: recorded only.
pp_dev_pmic_source() {
    local line
    line=$(dmesg 2>/dev/null | grep -m 1 'source: on=')
    line=${line#*source: }
    case $line in on=*) PMIC=$(printf '%s' "$line" | tr -d ' ') ;; esac
}
