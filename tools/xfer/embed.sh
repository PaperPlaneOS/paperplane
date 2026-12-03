#!/bin/sh
# Writes page_files.h for ppxferd: each file given as a C array, NAME (the file's name with '.'
# made '_') and NAME_len. POSIX sh and od only, so it runs in the build container; the output
# depends on the bytes alone.
#
#   sh embed.sh OUT.h page.html page.css page.js
set -eu
out=$1
shift
{
    printf '/* Made by embed.sh. Do not edit. */\n'
    for f in "$@"; do
        name=$(basename "$f" | tr '.-' '__')
        printf 'static const unsigned char %s[] = {\n' "$name"
        od -An -v -tx1 "$f" | sed -e 's/ *$//' -e 's/^ */0x/' -e 's/  */,0x/g' -e 's/$/,/' -e '/^0x,$/d'
        printf '};\nstatic const unsigned %s_len = %s;\n' "$name" "$(wc -c <"$f" | tr -d ' ')"
    done
} >"$out.tmp"
mv -f "$out.tmp" "$out"
