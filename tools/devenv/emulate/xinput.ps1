# SPDX-License-Identifier: GPL-3.0-or-later
# Windows' controllers for the emulator: WSL has no driver for them. Started by host-emulate.sh, it writes a line for
# each change, the inputs that are down, for "emulate.py pad -". XInput is a part of Windows, and has the controllers that
# work as an Xbox's. It ends when nobody reads any more, which the line of each second finds out.
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public static class PaperPlanePads {
    [StructLayout(LayoutKind.Sequential)]
    struct State {
        public uint Packet; public ushort Buttons; public byte L2, R2; public short LX, LY, RX, RY; public uint Unused;
    }

    // XInputGetState without a name: the same, with the guide button.
    [DllImport("xinput1_4.dll", EntryPoint = "#100")]
    static extern uint GetState(uint pad, out State state);

    static readonly string[] Names = { "dpup", "dpdown", "dpleft", "dpright", "start", "back", "l3", "r3",
                                       "l1", "r1", "guide", null, "south", "east", "west", "north" };

    static void Stick(StringBuilder line, string name, int x, int y) {
        const int far = 16384; // half of the way, as a worn stick does not rest in the middle
        if (x < -far) line.Append(name + "left ");
        if (x > far) line.Append(name + "right ");
        if (y > far) line.Append(name + "up ");
        if (y < -far) line.Append(name + "down ");
    }

    public static void Run() {
        var there = new bool[4];
        string last = null;
        for (int n = 0; ; n++) {
            var line = new StringBuilder();
            for (uint pad = 0; pad < 4; pad++) {
                State s;
                if (!there[pad] && n % 125 != 0) continue; // asking for one that is not there is slow
                there[pad] = GetState(pad, out s) == 0;
                if (!there[pad]) continue;
                for (int b = 0; b < 16; b++)
                    if ((s.Buttons >> b & 1) != 0 && Names[b] != null) line.Append(Names[b] + " ");
                if (s.L2 > 76) line.Append("l2 ");
                if (s.R2 > 76) line.Append("r2 ");
                Stick(line, "ls", s.LX, s.LY);
                Stick(line, "rs", s.RX, s.RY);
            }
            string now = line.ToString().TrimEnd();
            if (now != last || n % 125 == 0) {
                Console.Out.Write(now + "\n");
                Console.Out.Flush();
                last = now;
            }
            Thread.Sleep(8);
        }
    }
}
'@
try { [PaperPlanePads]::Run() } catch { exit 0 }
