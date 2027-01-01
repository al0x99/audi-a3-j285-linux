#!/usr/bin/env python3
"""Append the D5 observer to a private P3853 ramdisk. Opt in with rdinit=/d5-boot.

D5v1 times are guest uptime in centiseconds. '?' marks unknown values, including
truncated procfs snapshots. Only 'E ... reason=done' closes a full observation.
Samples 12..15 (180, 240, 300, 420 s) skip the process scan. R reports new complete
lines since the previous valid backend sample. Its time is the observation
time, not the event time. loss=1 breaks continuity. svc is the last registry
operation (R/U), step is connected/notification/published (1/2/3), and seq
counts completed sequences. Silence does not establish service absence.

An additional kernel argument d5_trace=1 opts into two HMI trace channels.
Only a successful opt-in expands the 8 KiB backend window. Read new bytes
plus 1026 bytes of overlap for an unfinished 1024-byte line and its boundary,
bounded by the size at stat time and 64 KiB. Overflow still reports loss.
Registry messages contain identifiers inside the guest's tmpfs backend.log.
Only the filtered summaries leave the guest. trace=0/1/? means off/applied/failed.

The --trace-startup copy requires both d5_trace=1 and d5_startup=1. It also
samples hmi.Ext.Startup and guest CPU PSI at the existing log checkpoints.
D43G is diagnostic only. See docs/evidence/D44-startup.md for its encoding.

The isolated --trace-media variant additionally requires d62_media=1.
D62M contains only fixed lifecycle codes from the existing log window.
See docs/evidence/D62-media-boot.md for the codebook and exclusions.

The isolated D65 experiment changes two ASCII digits of the final laboratory
init script in a private, already verified D44 copy. The observer is identical.

The separate --trace-pcm copy requires d5_pcm=1. After D5 exits normally it
samples ALSA playback procfs for 90 s at 1 Hz, starting 660 s after D5v1 B.
D49P S i=slot lo=cs hi=cs v=result,cards,devices,streams [card,device,sub,
state,format,channels,rate,appl_ptr,hw_ptr ...]. Only playback is counted.
Result 0 means readable inventory, 1 no asound tree, 2 unreadable inventory,
3 inconsistent inventory, 4 more than four streams, 5 observer error.
State 0 means closed, 1..9 follow the list in _PCM_FILTER, -2 unreadable
stream, -1 unknown or inconsistent. Other unknown fields are -1. Format
numbers are observer-local. Pointers are frames, not a signal recording.
Reject missing slots, reads spanning commands, changed streams or pointer
resets. D49P E rc=0 means normal end, 1 sleep failure, 2 clock failure.
"""
import argparse
import hashlib
import io
import json
import mmap
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile


BASE_SIZE = 1_527_059_120
BASE_SHA256 = "b73253e2ae054a04cfda8c927f17d082524d73564e4c1d1ed0279fd0b9c18370"
D44_SHA256 = "6c56759bd03a8a9f5a53d6ac9a31edfa84815a1a1f3ad67f2360156e6d0c8c6f"
D65_SHA256 = "c7db5cf842ed12fd1957ecd02494572742ab72068726e50c0f9b25ce204d4e8f"
D65_BASE_SHA256 = "ffa02b64ab9ba7d3b33b1d9903631652c7313e041ad06ec12d8ed13f8d5bcc9c"
D44_INIT_SHA256 = "c19966a81d6dde11eeda4fb2dc85cd33403d0ebd29eaf366cdae69767099cfc5"
D65_INIT_SHA256 = "2cc760d1091bbbd8ca5cc0bfb3b6b74446a0307352754a2da88124c0e05f0320"
D65_INIT_START = 1_522_448_676
D65_OFFSET = D65_INIT_START + 5154
MEDIA_CONFIG_SHA256 = "1396544680b789b78d643053a64b1c2b0fb99038fad0e92ba42542f6c0d66dfd"
MEDIA_SERVICES = ("EntertainmentSourcesServiceImpl", "PlayerRudiResourceImpl", "PlayerAspectRatioRudiResourceImpl",
                  "DrivesProviderService", "DrivesResourceRudiService", "FileBrowserSouthAdapterImpl",
                  "ItemsProviderService", "ItemsResourceRudiService", "UsbSourceProcessorImpl")


def _script(source: bytes, **fields: bytes) -> bytes:
    """Drop indentation to keep both guest files within their original size limits."""
    for name, value in fields.items():
        token = b"@" + name.encode("ascii") + b"@"
        if token not in source:
            raise ValueError(f"Missing D5 field: {name}")
        source = source.replace(token, value)
    return b"\n".join(line.lstrip(b" \t") for line in source.split(b"\n"))


# Only PID 1 hands off to the original init. No child setup changes its environment.
_BOOT = rb"""#!/bin/sh
trace_hmi() {
    local file=/app/config/tracing.json
    # Pin the exact layout before applying the range edit in the unpacked ramdisk.
    [ -f "$file" ] && [ ! -L "$file" ] &&
        [ "$(/bin/busybox sha256sum "$file")" = "a0389e0e861511ae4f03f9dfa36b15f0a7f31c09bb4f523ccb62348d8f6e94b8  $file" ] &&
        /bin/busybox sed -i '/"hmi":{/,/"core":{/ {
            s/"channel":{$/&"dsi.adapter.ProviderProxy":"info","comm.agent.Registry":"debug"@channel@,/
            s/"backends": {$/&"ConsoleBackend":{"enabled":true,"levels":{"channel":{"*":"off","dsi.adapter.ProviderProxy":"info","comm.agent.Registry":"debug"@channel@}}},/
        }' "$file" &&
        [ "$(/bin/busybox sha256sum "$file")" = "@digest@  $file" ]
}

if [ "$$" = 1 ]; then
    if [ "${mmi_mode:-}" = MMI-Paired ]; then
        # A failed fork terminates non-interactive ash before the next command.
        trap 'exec /init "$@"' EXIT
        # ash opens /dev/null for background jobs before /init mounts devtmpfs.
        if [ -c /dev/null ] || /bin/busybox mknod /dev/null c 1 3; then
            trace=0
            if [ "${d5_trace:-}" = 1 ]@guard@; then
                trace_hmi 2>/dev/null && trace=1 || trace='?'
            fi
            /bin/busybox sh /d5-boot observe "$trace" &
        fi
        trap - EXIT
    fi
    exec /init "$@"
fi
[ "$1" = observe ] && [ "${mmi_mode:-}" = MMI-Paired ] || exit 0
bb=/bin/busybox
case $2 in 0|1) trace=$2 ;; *) trace='?' ;; esac
export LC_ALL=C
set -fo pipefail

clock() {
    read -r up _ </proc/uptime || return 1
    case $up in
        *[!0-9.]*|*.*.*|.*) return 1 ;;
        *.[0-9][0-9]) ;;
        *) return 1 ;;
    esac
    # Strip leading zeros before ash can interpret 08 or 09 as octal.
    cs=${up%.*}${up#*.}
    while [ "${cs#0}" != "$cs" ]; do cs=${cs#0}; done
    [ "${#cs}" -le 15 ] && [ "${cs:-0}" -ge "$now" ] || return 1
    now=${cs:-0}
}

ready() {
    [ -c /dev/null ] || return 1
    exec </dev/null 2>/dev/null
    while read -r _ path fs _; do
        if [ "$path $fs" = "/tmp tmpfs" ]; then clock; return; fi
    done </proc/mounts
    return 1
}

tries=0 now=0
until ready; do
    tries=$((tries+1))
    [ "$tries" -lt 40 ] && $bb usleep 250000 || exit 0
done
t0=$now
printf 'D5v1 B t0=%s\n' "$t0"

scan() {
    bit=1
    new=0
    for path in broker.log mcp.log backend.log rstp.log rstp/isotp native.pids \
        persistenceTNG_mibhigh.log rstp_fpk.log rstpfpk/kombisync native_bl.log \
        mcp_languagemaster.log navStartup.log servicemgrmibhigh.log esohwr.log; do
        if [ $((seen & bit)) = 0 ] && [ ! -L "/tmp/$path" ]; then
            case $path in
                */*) [ -S "/tmp/$path" ] ;;
                *) [ -f "/tmp/$path" ] ;;
            esac && new=$((new | bit))
        fi
        bit=$((bit*2))
    done
    seen=$((seen | new))
}

meta() {
    [ ! -L "$1" ] && [ -f "$1" ] && $bb stat -c '%d %i %s' "$1"
}

roles="persistenceTNG_mibhigh rstp_fpk native_bl mcp_languagemaster navStartup servicemgrmibhigh esohwr"
cursor=0 logid='' step=0 svc='?'
# shellcheck disable=SC2086
window() {
    value='?'
    cut='?'
    before=$(meta "$2") || return
    size=${before##* }
    skip=0
    if [ "$1" = n ]; then
        [ "$size" -le 1024 ] || size=1024
        data=$($bb head -c 1024 "$2" | $bb awk -v src=n -v roles="$roles" \
            -v size="$size" @media_filter@-f /d5-filter.awk) || return
    else
        offset=$cursor loss=0
        if [ "$1" = be ] && [ "$logid" ] &&
            { [ "$logid" != "${before% *}" ] || [ "$cursor" -gt "${before##* }" ]; }; then
            offset=0 loss=1
        fi
        block=8192 chunks=1
        if [ "$1" = be ] && [ "$trace" = 1 ]; then
            block=$((size-offset+1026))
            [ "$block" -ge 8192 ] || block=8192
            [ "$block" -le 65536 ] || block=65536
            [ "$block" -le "$size" ] || block=$size
            if [ "$block" -eq 0 ]; then block=1 chunks=0; fi
        fi
        if [ "$size" -gt "$block" ]; then skip=$((size-block)); size=$block; fi
        data=$($bb dd if="$2" iflag=skip_bytes bs="$block" count="$chunks" skip="$skip" |
            $bb awk -v src="$1" -v cut="$((skip>0))" -v size="$size" -v delta=1 \
                -v prev="$((offset-skip))" -v loss="$loss" -v step="$step" -v svc="$svc" \
                @media_filter@-f /d5-filter.awk) || return
    fi
    after=$(meta "$2") || return
    [ "${before% *}" = "${after% *}" ] && [ "${after##* }" -ge "${before##* }" ] || return
    value=$data
    cut=$((skip>0))
    # Commit the cursor only after the stable-file checks. An incomplete line
    # becomes new when its terminating LF crosses this byte offset.
    if [ "$1" = be ] && [ "$data" != "?" ]; then
        set -- $data
        value=$1 step=$2 svc=$3@event@
        shift @count@
        radio="svc=$svc step=$step $*"
        logid=${before% *} cursor=${before##* }
    fi
}

# Split the stat suffix after the last ')'. Field 22 is word 20 in that suffix.
# shellcheck disable=SC2086
state() {
    s='?'
    case $2 in ''|0*|*[!0-9]*) return ;; esac
    pid=$2
    dir=/proc/$pid
    case $1 in
        rstp_fpk) want=/usr/bin/rstp ;;
        navStartup) want=/opt/navigation/bin/$1 ;;
        esohwr) want=/opt/hwr/bin/$1 ;;
        esoposprovider) want=/opt/esoposprovider/bin/$1 ;;
        *) want=/usr/bin/$1 ;;
    esac
    read -r first <"$dir/stat" || return
    exe=$($bb readlink "$dir/exe") || exe=''
    read -r last <"$dir/stat" || return
    [ "${first%% *}" = "$pid" ] && [ "${last%% *}" = "$pid" ] || return
    set -- ${first##*) }
    tick=${20}
    set -- ${last##*) }
    case $tick in ''|*[!0-9]*) return ;; esac
    [ "$tick" = "${20}" ] || return
    case $1 in [RSDZTtXxKWPI]) ;; *) return ;; esac
    # A zombie has no exe link. Report it only for an already identified task.
    if [ "${exe#/ivi}" != "$want" ]; then
        case "$births" in *" $pid:$tick:$want "*) [ "$1" = Z ] && s=Z ;; esac
        return
    fi
    case "$births" in
        *" $pid:$tick:$want "*) ;;
        *" $pid:"*) return ;;
        *) births="$births $pid:$tick:$want " ;;
    esac
    s=$1
}

# The final sentinel must be on its own line after a successful, complete read.
drivers() {
    fields=$({ $bb head -c "$(($2+1))" "$1" && printf '!\n'; } |
        $bb awk -v src="$3" -v size="$2" @media_filter@-f /d5-filter.awk) || fields='? ?'
}

# The filter emits fixed, space-delimited fields. Globbing is disabled.
# shellcheck disable=SC2086
processes() {
    window n /tmp/native.pids
    set -- $value
    n=
    for role in $roles; do
        state "$role" "$1"
        n=$n$s
        if [ "$#" -gt 0 ]; then shift; fi
    done
    kp=
    for role in mibkombisync2service esoposprovider; do
        state "$role" "$($bb pidof "$role")"
        kp=$kp$s
    done
    drivers /proc/net/unix 32768 unix
    set -- $fields
    b=$1 f=$2
    drivers /proc/tty/driver/ttyAMA 4096 tty
    set -- $fields
    tx=$1 rx=$2
}

sample() {
    lo=$now
    if [ "$index" -lt 12 ]; then
        processes
    else
        n='???????' kp='??' b='?' f='?' tx='?' rx='?'
    fi
    window sm /tmp/servicemgrmibhigh.log
    sm=$value sc=$cut
    @reset@radio='svc=? step=? loss=? reg=? unreg=? conn=? notify=? pub=? usb=? seq=?'
    window be /tmp/backend.log
    @pressure@clock || finish clock
    printf 'D5v1 S i=%s a=%s lo=%s hi=%s gap=%s n=%s kp=%s b=%s f=%s tx=%s rx=%s sm=%s be=%s cut=%s%s\n' \
        "$index" "$anchor" "$lo" "$now" "$gap" "$n" "$kp" "$b" "$f" "$tx" "$rx" "$sm" "$value" "$sc" "$cut"
    printf 'D5v1 R i=%s t=%s trace=%s %s\n' "$index" "$now" "$trace" "$radio"
@emit@}

finish() {
    printf 'D5v1 E t=%s sent=%s skipped=%s reason=%s\n' "$now" "$sent" "$skipped" "$1"
    @pcm@exit 0
}

seen=0 scans=0 sent=0 skipped=0
prev='?' next=$t0 fallback=$((t0+9000))
anchor='' births=''
set -- 0 2 5 8 12 20 30 40 60 80 100 120 180 240 300 420
while :; do
    if [ "$#" -gt 4 ] && [ "$now" -ge "$next" ] && [ "$scans" -lt 211 ]; then
        start=$now
        scan
        scans=$((scans+1))
        clock || finish clock
        if [ "$new" -ne 0 ]; then
            printf 'D5v1 P lo=%s hi=%s new=%04x\n' "$prev" "$now" "$new"
        fi
        prev=$start
        next=$((t0+((start-t0)/100+1)*100))
        if [ -z "$anchor" ]; then
            if [ $((new & 4096)) -ne 0 ] && [ "$now" -le "$fallback" ]; then
                anchor=M base=$now
            elif [ "$now" -ge "$fallback" ]; then
                anchor=F base=$fallback
            fi
        fi
    fi
    # Consume elapsed deadlines but emit only the most recent snapshot.
    if [ -n "$anchor" ]; then
        gap=-1
        while [ "$#" -gt 0 ] && [ "$now" -ge $((base+100*$1)) ]; do
            gap=$((gap+1))
            shift
        done
        if [ "$gap" -ge 0 ]; then
            index=$((15-$#))
            sample
            sent=$((sent+1))
            skipped=$((skipped+gap))
            [ "$#" -gt 0 ] || finish 'done'
        fi
    fi
    wake=$next
    if [ "$anchor" ] && { [ "$#" -le 4 ] || [ $((base+100*$1)) -lt "$wake" ]; }; then
        wake=$((base+100*$1))
    fi
    if [ "$wake" -gt "$now" ]; then
        prior=$now
        $bb usleep "$(((wake-now)*10000))" || finish sleep
        clock && [ "$now" -gt "$prior" ] || finish clock
    else
        clock || finish clock
    fi
done
"""

_FILTER = rb"""BEGIN {
    @names@split("DSIKombiSync,0 DSIUnifiedTuner,0 DSIStartup,0 DSIStartup,1 DSIPersistence2,0 DSIDataExchangeService,0 DSIAudioManagement,0 DSIHybridRadio,0", key)
    split("kombisync radio startup startup persistence dataexchangeservice audio connectedradio", pkg)
    for(i=1;i<=8;i++) {
        slot[key[i]]=slot["org.dsi.ifc." pkg[i] "." key[i]]=i
        st[i]="-"
    }
    slot["org.dsi.ifc.kombisync2." key[1]]=1
    n=split("DISCONNECTED CONNECTING CONNECTED DISCONNECTING RETRY CONNECTING_ABORT DISCONNECTING_RESTART UNRECOVERABLE_ERROR SERVICE_AVAILABLE SERVICE_UNAVAILABLE", vals)
    for(i=1;i<=n;i++) d[vals[i]]=i-1
    d["INVALID"]="X"
    n=split("AS_UNDEFINED AS_INITIALIZING AS_INITIALIZED AS_RUNNING AS_STOPPED", vals)
    for(i=1;i<=n;i++) a[vals[i]]=i-1
    k=p=h=r=f="-"
    tx=rx="?"
    if(loss) { step=0; svc="?" }
    if(src=="n") {
        n=split(roles,names)
        for(i=1;i<=n;i++) pid[names[i]]="?"
    }
}
{
    consumed+=length($0)+1
    if(src=="unix" || src=="tty") {
        complete=($0=="!")
        if(src=="unix") {
            if(NR==1) header=($1=="Num" && $6=="St" && $7=="Inode" && $8=="Path")
            else if(!complete && (NF<7 || $6!~/^[0-9a-fA-F][0-9a-fA-F]$/)) bad=1
            if($6=="03" && $8=="@/tmp/broker") broker++
            if($6=="03" && $8=="/tmp/rstpfpk/kombisync") fpk++
        } else if($1=="1:") {
            for(i=2;i<=NF;i++) {
                if(length($i)>23) continue
                if($i~/^tx:[0-9]+$/) tx=substr($i,4)
                if($i~/^rx:[0-9]+$/) rx=substr($i,4)
            }
        }
        next
    }
    if(NR==1 && cut && consumed>prev) { loss=1; step=0; svc="?" }
    @overflow@if(consumed>size || (NR==1 && cut) || length($0)>1024) next
    sub(/\r$/,"")
    if(src=="n") {
        if(NF==2 && $1 in pid && $2~/^[1-9][0-9]*$/ && length($2)<=10)
            pid[$1]=(++seen[$1]==1 ? $2 : "?")
    } else if(src=="sm") {
        if(match($0,/(^|[ \t])app='(mibkombisync2serverApp|EsoPosProvider)' event='app-state-report' state='AS_[A-Z_]+'$/)) {
            split(substr($0,RSTART),msg,"'")
            if(msg[6] in a) {
                if(msg[2]=="mibkombisync2serverApp") k=a[msg[6]]
                else p=a[msg[6]]
            }
        }
        if($0 ~ /(^|[ \t])DSIKombiSync: connecting agent 'hmi'$/) h=1
    } else if(src=="be") {
        fresh=consumed>prev
        @media_decode@@decode@if($0=="RadioLab published") {
            r=1
            if(fresh) {
                pub++
                if(step==2) { step=3; seq++ }
            }
        }
        if($0=="RadioLab registrationFailed") { f=1; if(fresh) step=0 }
        if(fresh && $0=="MediaLab USB ready") usb++
        if(fresh && $0=="RadioLab setNotification") {
            notify++
            if(step) step=2
        }
        if(fresh && match($0,/(^|[ \t])(un)?registerService #[0-9]+:\['dsi\.radio\.DSIUnifiedTuner'=[0-9a-fA-F-]+:0x0:[0-9a-fA-F-]+\]$/)) {
            if(substr($0,RSTART)~/unregisterService #/) { unreg++; svc="U" }
            else { reg++; svc="R" }
            step=0
        }
        if(match($0,/\[[A-Za-z0-9.]+,[0-9]+\]: ProviderState changed from=[A-Z_]+, to=[A-Z_]+$/)) {
            split(substr($0,RSTART+1),msg,/\]: ProviderState changed from=|, to=/)
            if(msg[1] in slot && msg[3] in d) {
                i=slot[msg[1]]
                st[i]=d[msg[3]]
                if(fresh && i==2) {
                    step=(msg[3]=="CONNECTED")
                    conn+=step
                }
            }
        }
    }
}
END {
    if(src=="unix" || src=="tty") {
        if(!complete || consumed>size+2) print "? ?"
        else if(src=="tty") print tx,rx
        else if(header && !bad) print broker+0,fpk+0
        else print "? ?"
    } else if(consumed<size || consumed>size+1) print "?"
    else if(src=="n") {
        for(i=1;i<=n;i++) printf "%s ",pid[names[i]]
    } else if(src=="sm") printf "%s%s%s\n",k,p,h
    else if(src=="be") {
        for(i=1;i<=8;i++) printf "%s",st[i]
        printf "%s%s",r,f
        if(delta) printf " %d %s@extra@ loss=%d reg=%d unreg=%d conn=%d notify=%d pub=%d usb=%d seq=%d",step,svc,@value@loss,reg,unreg,conn,notify,pub,usb,seq
        print ""
    } else print "?"
}
"""


# One shell read per checkpoint, before the time shared by S, R and D43G.
_PRESSURE = rb"""psi=?
if [ "$trace" = 1 ] && read -r kind _ _ _ total 2>/dev/null </proc/pressure/cpu; then
    us=${total#total=}
    case $us in
        ''|*[!0-9]*) ;;
        *) [ "$kind" = some ] && [ "$us" != "$total" ] && [ "${#us}" -le 20 ] && psi=$us ;;
    esac
fi
"""
_EMIT = rb"""if [ "$trace" = 1 ]; then
    [ "$gap" = 0 ] || goals=?
    printf 'D43G i=%s t=%s events=%s psi=%s\n' "$index" "$now" "$goals" "$psi"@media_emit@
fi
"""

# Only pairs of numeric identifiers leave the guest. Keep order within each
# window and reject ambiguous duplicates instead of counting them as retries.
_GOALS = rb"""if(src=="be") {
    split("kombisync.early tuner.source.UNIFIED tuner.source.FM tuner.context.general",goals)
    split("Goal is starting|Goal timedout|TimedOut-Goal reached|Goal timedout (giving up)|Goal reached",events,"[|]")
    for(x=1;x<=4;x++)for(y=1;y<=5;y++)codes[events[y]": goal."goals[x]]=x""y
    ordered="-"
}
"""
_OVERFLOW = rb"""if(src=="be"&&consumed>prev&&length($0)>1024&&index($0,"[Choreograph]"))ordered="?"
"""
_DECODE = rb"""if(fresh&&match($0,/(^|[ \t])\[Choreograph\]: /)){
    event=substr($0,RSTART+RLENGTH)
    if(event in codes)ordered=(ordered=="?"||dup[event]++ ? "?" : ordered codes[event])
}
"""

# Share the existing cursor and byte budget. Match the service being started,
# never a class mentioned in its summary, dependencies or exception details.
_MEDIA_EMIT = rb'''
    [ "$gap" = 0 ] || media=?
    printf 'D62M i=%s t=%s events=%s\n' "$index" "$now" "$media"'''
_MEDIA_OVERFLOW = rb"""if(src=="be"&&consumed>prev&&consumed<=size&&length($0)>1024)mf=1
"""
_MEDIA_FILTER = rb"""BEGIN {
    if(src=="be") {
        split("@services@",mc)
        for(mi=1;mi<=9;mi++)mids[mc[mi]]=mi
    }
}
function media(line,  msg,kind,id,name,z){
    if(line~/^MediaLab USB failed [a-zA-Z0-9_$]+$/){ id=0;kind=2 }
    else if(match(line,/(^|[ \t])\[SDK\]/)){
        msg=substr(line,RSTART+RLENGTH)
        if(match(msg,/^\[ServiceLC\([A-Za-z0-9_$]+\)\.Running\.enter\] (before Service#start invocation for |failed to start service )/)){
            z=substr(msg,1,RLENGTH)
            kind=index(z,"before Service#start invocation for ")?1:2
            sub(/^\[ServiceLC\(/,"",z)
            name=substr(z,1,index(z,")")-1)
        }else if(msg~/^ Not started [A-Za-z0-9_$]+\(.*\) .* - waited for [0-9]+ [A-Za-z]+$/){
            sub(/^ Not started /,"",msg)
            name=substr(msg,1,index(msg,"(")-1);kind=3
        }else if(msg~/^ Service [A-Za-z0-9_$]+( serving as: .*)? started after timeout has been hit\. It took [0-9]+ [A-Za-z]+ to start\.$/){
            sub(/^ Service /,"",msg)
            name=substr(msg,1,index(msg," ")-1);kind=4
        }else return
        if(!(name in mids)) return
        id=mids[name]
    }else return
    if(length(mo)>=48||mk[id,kind]++){mf=1;return}
    mo=mo id kind
}
"""
MEDIA_FILTER = _script(_MEDIA_FILTER, services=" ".join(MEDIA_SERVICES).encode("ascii"))


# Start after the original observer. Use absolute deadlines and skip late
# slots. The procfs reader never opens a sound device or requests a driver.
_PCM_SAMPLE = rb"""if [ "$1" = 'done' ] && [ "${d5_pcm:-}" = 1 ]; then
    first=$((t0+66000)) end=$((t0+75000)) sent=0 rc=0
    wake=$first
    printf 'D49P B start=%s stop=%s period=100\n' "$first" "$end"
    while [ "$wake" -lt "$end" ]; do
        if [ "$now" -lt "$wake" ]; then
            prior=$now
            $bb usleep "$(((wake-now)*10000))" || { rc=1; break; }
            clock && [ "$now" -gt "$prior" ] || { rc=2; break; }
            continue
        fi
        [ "$now" -lt "$end" ] || break
        i=$(((now-first)/100)) lo=$now
        if [ -d /proc/asound ]; then
            v=$($bb awk -v root=/proc/asound -f /d5-pcm.awk) || v='5,-1,-1,-1'
        else
            v='1,-1,-1,-1'
        fi
        clock || { rc=2; break; }
        [ "$now" -lt "$end" ] || break
        printf 'D49P S i=%s lo=%s hi=%s v=%s\n' "$i" "$lo" "$now" "$v"
        sent=$((sent+1)) wake=$((first+(i+1)*100))
    done
    printf 'D49P E t=%s sent=%s missed=%s rc=%s\n' "$now" "$sent" "$((90-sent))" "$rc"
fi
"""

# Numeric fields only. Keep pointers as decimal strings, including values
# above the exact integer range of AWK's floating-point representation.
_PCM_FILTER = rb"""function emit(code,c,d,n,tail) {
    printf "%d,%d,%d,%d%s\n",code,c,d,n,tail
    exit
}
function number(s,limit) {
    return (s ~ /^(0|[1-9][0-9]*)$/ && length(s)<=limit) ? (s "") : "-1"
}
function params(file,status,    line,r,n,f,k,v) {
    while((r=(getline line < file))>0) {
        if(++n>32 || length(line)>256) {r=-1;break}
        if(line=="closed" || line=="no setup") {empty[status]=line;continue}
        if(split(line,f,/[ \t]*:[ \t]*/)!=2)continue
        k=f[1]; v=f[2]
        if(status ? k!~/^(state|appl_ptr|hw_ptr)$/ : k!~/^(channels|format|rate)$/)continue
        if(k in a)bad=1
        if(k=="rate")sub(/[ \t]+\([0-9]+\/[0-9]+\)$/,"",v)
        a[k]=v
    }
    close(file)
    if(empty[status] && n!=1)bad=1
    return r==0 && n>0
}
function stream(path,    s,f) {
    delete a; delete empty; bad=0
    if(!params(path "hw_params",0) || !params(path "status",1))return "-2" none
    if(bad)return "-1" none
    if(empty[0]=="closed" && empty[1]=="closed")return "0" none
    if(empty[0]=="closed" || empty[1] || !(a["state"] in states))return "-1" none
    s=states[a["state"]]
    if(empty[0] && s!=1)return "-1" none
    f=(a["format"] in formats) ? formats[a["format"]] : -1
    return s "," f "," number(a["channels"],3) "," number(a["rate"],7) "," number(a["appl_ptr"],20) "," number(a["hw_ptr"],20)
}
BEGIN {
    none=",-1,-1,-1,-1,-1"
    n=split("OPEN SETUP PREPARED RUNNING XRUN DRAINING PAUSED SUSPENDED DISCONNECTED",b)
    for(i=1;i<=n;i++)states[b[i]]=i
    n=split("S16_LE S24_LE S32_LE S24_3LE FLOAT_LE U8",b)
    for(i=1;i<=n;i++)formats[b[i]]=i
    path=root "/cards"
    while((r=(getline line < path))>0) {
        if(++lines>128 || length(line)>512)emit(3,-1,-1,-1)
        if(line=="--- no soundcards ---") {missing++;continue}
        if(line ~ /^[ \t]*[0-9]+[ \t]+\[/) {
            c=line+0
            if(c>31 || c in cards)emit(3,-1,-1,-1)
            cards[c]=1; nc++
        } else if(!nc || line!~/^[ \t]/)emit(3,-1,-1,-1)
    }
    close(path)
    if(r<0)emit(2,-1,-1,-1)
    if(nc ? missing : missing!=1)emit(3,-1,-1,-1)
    path=root "/pcm"
    while((r=(getline line < path))>0) {
        if(++lines>256 || length(line)>512 || line!~/^[0-9]+-[0-9]+:/)emit(3,nc,-1,-1)
        sub(/[ \t]+$/,"",line)
        n=split(line,b,/[ \t]*:[ \t]*/)
        split(b[1],id,"-"); c=id[1]+0; d=id[2]+0
        if(!(c in cards) || d>255 || (c,d) in seen)emit(3,nc,-1,-1)
        seen[c,d]=1
        capture=(b[n]~/^capture [0-9]+$/)
        if(capture)n--
        if(b[n]!~/^playback [1-9][0-9]*$/) {
            if(capture && line!~/: playback /)continue
            emit(3,nc,-1,-1)
        }
        total=substr(b[n],10)+0
        if(total>256)emit(3,nc,-1,-1)
        nd++
        for(j=0;j<total;j++) {
            ns++
            if(ns<=4) {
                keys[ns]=c "," d "," j
                paths[ns]=root "/card" c "/pcm" d "p/sub" j "/"
            }
        }
    }
    close(path)
    if(r<0)emit(2,nc,-1,-1)
    if(ns>4)emit(4,nc,nd,ns)
    for(i=1;i<=ns;i++)out=out " " keys[i] "," stream(paths[i])
    emit(0,nc,nd,ns,out)
}
"""
PCM_FILTER = _script(_PCM_FILTER)


def _scripts(startup: bool, pcm: bool = False, media: bool = False) -> tuple[bytes, bytes]:
    if startup and pcm:
        raise ValueError("Choose only one supplementary D5 observer")
    if media and not startup:
        raise ValueError("Media lifecycle tracing requires startup tracing")
    # Compile fixed profiles so ordinary D5, D5R, D43G and D49P bytes stay identical.
    channel = guard = event = reset = overflow = extra = value = b""
    digest = b"2c7d893a7f6c7a1f4f59072f3ccfd8a0d8d28888cac4fbbebba1f47ab7a52ef6"
    if startup:
        channel = b',"hmi.Ext.Startup":"info"'
        digest = b"922ade6a1af4cbe6d25f60dab1885e944a655de63c3d42983797a783fd308f96"
        guard = b' && [ "$d5_startup" = 1 ]'
        event, reset = b" goals=$4", b"goals=?"
        overflow, extra, value = _OVERFLOW, b" %s", b'(loss?"?":ordered),'
    if media:
        channel += b',"hmi.mw.media.service.lifecycle":"info","hmi.mw.filebrowser.service.lifecycle":"info"'
        digest = MEDIA_CONFIG_SHA256.encode("ascii")
        guard += b' && [ "$d62_media" = 1 ]'
        event += b" media=$5"
        reset += b" media=?"
        overflow += _MEDIA_OVERFLOW
        extra += b" %s"
        value += b'(loss||mf?"?":"-"mo),'
    boot = _script(_BOOT, channel=channel, digest=digest, guard=guard, event=event,
                   count=b"5" if media else b"4" if startup else b"3",
                   reset=reset + b"\n" if startup else b"", pressure=_PRESSURE if startup else b"",
                   emit=_script(_EMIT, media_emit=_MEDIA_EMIT if media else b"") if startup else b"",
                   media_filter=b"-f /d62.awk " if media else b"", pcm=_PCM_SAMPLE if pcm else b"")
    if startup or pcm:
        # Leave space for the optional probe without relaxing the guest size limits.
        boot = b"".join(line for line in boot.splitlines(keepends=True) if not line.startswith(b"# "))
    awk = _script(_FILTER, names=_GOALS if startup else b"", overflow=overflow,
                  media_decode=b"if(fresh)media($0)\n" if media else b"",
                  decode=_DECODE if startup else b"", extra=extra, value=value)
    if (not 0 < len(boot) <= 8192 or not 0 < len(awk) <= 4096 or (pcm and not 0 < len(PCM_FILTER) <= 4096)
            or (media and not 0 < len(MEDIA_FILTER) <= 4096)):
        raise ValueError("D5 script outside the allowed size range")
    return boot, awk


BOOT, FILTER = _scripts(False)


def _entries(startup: bool, pcm: bool, media: bool = False):
    boot, awk = _scripts(startup, pcm, media)
    yield "d5-boot", 0o100700, boot
    yield "d5-filter.awk", 0o100400, awk
    if pcm:
        yield "d5-pcm.awk", 0o100400, PCM_FILTER
    if media:
        yield "d62.awk", 0o100400, MEDIA_FILTER
    yield "TRAILER!!!", 0, b""


def _segment(*, trace_startup: bool = False, trace_pcm: bool = False, trace_media: bool = False) -> bytes:
    out = io.BytesIO()
    for path, mode, data in _entries(trace_startup, trace_pcm, trace_media):
        name = path.encode("ascii")
        fields = (out.tell() // 4 + 1, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name) + 1, 0)
        out.write(b"070701" + b"".join(b"%08x" % x for x in fields) + name + b"\0")
        out.write(b"\0" * (-out.tell() % 4))
        out.write(data)
        out.write(b"\0" * (-out.tell() % 4))
    return out.getvalue()


def _verify(image: mmap.mmap, segment: bytes, *, trace_startup: bool = False, trace_pcm: bool = False,
            trace_media: bool = False) -> dict:
    digest = hashlib.sha256(memoryview(image)[:BASE_SIZE])
    if (digest.hexdigest() != BASE_SHA256 or len(image) != BASE_SIZE + len(segment)
            or image[BASE_SIZE:] != segment):
        raise ValueError("Ramdisk changed during copy")
    digest.update(segment)

    # Inspect every file type, including guest links, without extracting anything.
    offset = trailers = 0
    extra = []
    while offset < len(image):
        if image[offset] == 0:
            offset += 1
            continue
        h = image[offset:offset+110]
        if offset % 4 or len(h) != 110 or h[:6] not in (b"070701", b"070702"):
            raise ValueError(f"Bad newc header at {offset}")
        mode, size, namesize = (int(h[i:i+8], 16) for i in (14, 54, 94))
        if not 0 < namesize <= 4096:
            raise ValueError(f"Bad newc path length at {offset}")
        raw = image[offset+110:offset+110+namesize]
        start = (offset+110+namesize+3) & ~3
        end = (start+size+3) & ~3
        if not raw.endswith(b"\0") or b"\0" in raw[:-1] or end > len(image):
            raise ValueError(f"Bad newc entry at {offset}")
        name = raw[:-1].decode()
        if offset < BASE_SIZE:
            path = PurePosixPath(name.lstrip("/"))
            if (end > BASE_SIZE or ".." in path.parts or
                    str(path) in ("d5-boot", "d5-filter.awk", "d5-pcm.awk", "d62.awk")):
                raise ValueError("D5 would replace an existing path or cross a segment boundary")
            trailers += name == "TRAILER!!!"
        else:
            extra.append((name, mode, image[start:start+size]))
        offset = end
    if trailers != 7 or extra != list(_entries(trace_startup, trace_pcm, trace_media)):
        raise ValueError("Unexpected D5 archive contents")
    result = dict(source_sha256=BASE_SHA256, sha256=digest.hexdigest(), size=len(image), segments=8,
                  files={name: len(data) for name, _, data in extra[:-1]})
    if trace_startup:
        result["trace_startup"] = True
    if trace_pcm:
        result["trace_pcm"] = True
    if trace_media:
        result.update(trace_media=True, expected_config_sha256=MEDIA_CONFIG_SHA256)
    return result


def _limit_parallel_goals(out, result: dict) -> None:
    """Edit only the second init, before the private temporary inode is published."""
    info = os.fstat(out.fileno())
    if (result["sha256"] != D44_SHA256 or info.st_mode != 0o100600 or info.st_nlink != 1
            or info.st_uid != os.getuid() or info.st_size != result["size"]):
        raise ValueError("Expected an exclusive D44 image")
    # This pinned 070701 record has a 110-byte header, 'init\0' and one pad byte.
    out.seek(D65_INIT_START - 116)
    header = out.read(116)
    launcher = out.read(11_556)
    if (header[:6] != b"070701" or header[110:] != b"init\0\0"
            or [int(header[i:i+8], 16) for i in (14, 22, 30, 38, 54, 94, 102)]
            != [0o100755, 0, 0, 1, len(launcher), 5, 0]
            or hashlib.sha256(launcher).hexdigest() != D44_INIT_SHA256):
        raise ValueError("Unexpected laboratory launcher or archive permissions")
    expected = launcher.replace(b"-Dstartup.choreograph.parallel.goals=48", b"-Dstartup.choreograph.parallel.goals=16")
    if expected != launcher[:5154] + b"16" + launcher[5156:]:
        raise ValueError("Unexpected parallel goal setting")
    out.seek(D65_OFFSET)
    out.write(b"16")
    out.flush()
    with mmap.mmap(out.fileno(), 0, access=mmap.ACCESS_READ) as copy:
        actual = copy[D65_INIT_START:D65_INIT_START+len(launcher)]
        digest = hashlib.sha256(memoryview(copy)[:BASE_SIZE])
        if (actual != expected or hashlib.sha256(actual).hexdigest() != D65_INIT_SHA256
                or digest.hexdigest() != D65_BASE_SHA256):
            raise ValueError("Unexpected D65 launcher change")
        digest.update(copy[BASE_SIZE:])
        if digest.hexdigest() != D65_SHA256:
            raise ValueError("Unexpected D65 image")
    result.update(parallel_goals=16, reference_sha256=D44_SHA256, sha256=D65_SHA256,
                  effective_base_sha256=D65_BASE_SHA256, init_sha256=D65_INIT_SHA256, delta_offset=D65_OFFSET)


def build(source: Path, destination: Path, *, trace_startup: bool = False, trace_pcm: bool = False,
          trace_media: bool = False, parallel_goals: int | None = None) -> dict:
    """Create and verify one exclusive copy of the known paired radio.cpio."""
    if parallel_goals is not None:
        if type(parallel_goals) is not int or parallel_goals != 16 or not trace_startup or trace_pcm or trace_media:
            raise ValueError("Only 16 parallel goals on the D44 observer are supported")
        directory = destination.parent.lstat()
        if (not destination.parent.resolve().is_relative_to("/dev/shm") or directory.st_mode != 0o040700
                or directory.st_uid != os.getuid()):
            raise ValueError("D65 requires a private 0700 directory in /dev/shm")
    segment = _segment(trace_startup=trace_startup, trace_pcm=trace_pcm, trace_media=trace_media)
    if os.path.lexists(destination):
        raise FileExistsError(f"Destination exists: {destination}")
    info = source.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size != BASE_SIZE:
        raise ValueError("Expected the P3853 paired ramdisk")
    with source.open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != BASE_SHA256:
            raise ValueError("Unexpected P3853 paired ramdisk SHA-256")
        src.seek(0)
        # Publish the verified 0600 inode exclusively, even if another builder raced us.
        with tempfile.NamedTemporaryFile(dir=destination.parent) as out:
            while out.tell() < BASE_SIZE:
                block = src.read(min(BASE_SIZE - out.tell(), 1024 * 1024))
                if not block:
                    raise ValueError("Ramdisk truncated during copy")
                out.write(block)
            out.write(segment)
            out.flush()
            with mmap.mmap(out.fileno(), 0, access=mmap.ACCESS_READ) as image:
                result = _verify(image, segment, trace_startup=trace_startup, trace_pcm=trace_pcm,
                                 trace_media=trace_media)
            if parallel_goals is not None:
                _limit_parallel_goals(out, result)
            os.link(out.name, destination)
            return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("source", type=Path, help="Original paired radio.cpio")
    parser.add_argument("destination", type=Path, help="New private ramdisk path")
    trace = parser.add_mutually_exclusive_group()
    trace.add_argument("--trace-startup", action="store_true",
                       help="Build the startup observer (requires d5_trace=1 d5_startup=1 at boot)")
    trace.add_argument("--trace-pcm", action="store_true",
                       help="Build the passive playback observer (requires d5_pcm=1 at boot)")
    args = parser.parse_args()
    try:
        print(json.dumps(build(args.source, args.destination, trace_startup=args.trace_startup,
                               trace_pcm=args.trace_pcm), sort_keys=True))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
