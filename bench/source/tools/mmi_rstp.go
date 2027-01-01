//go:build linux && arm64

package main

import (
	"bufio"
	"fmt"
	"io"
	"net"
	"os"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"
)

func check(err error) {
	if err != nil {
		panic(err)
	}
}
func openTTY(link string) (*os.File, *os.File) {
	f, err := os.OpenFile("/dev/ptmx", os.O_RDWR|syscall.O_NOCTTY, 0)
	check(err)
	var v int32
	for _, req := range []uintptr{syscall.TIOCSPTLCK, syscall.TIOCGPTN} {
		_, _, err := syscall.Syscall(syscall.SYS_IOCTL, f.Fd(), req, uintptr(unsafe.Pointer(&v)))
		if err != 0 {
			panic(err)
		}
	}
	path := fmt.Sprintf("/dev/pts/%d", v)
	check(os.Chown(path, 1090, 1090))
	keep, err := os.OpenFile(path, os.O_RDWR|syscall.O_NOCTTY, 0)
	check(err)
	check(os.Symlink(path, link))
	return f, keep
}

// Keep native stdout line buffered even when the silent run produces few logs.
func captureLog(link, path string) *os.File {
	log, err := os.Create(path)
	check(err)
	master, slave := openTTY(link)
	go func() {
		defer log.Close()
		defer master.Close()
		_, err := io.Copy(log, master)
		check(err)
	}()
	return slave
}

func bridge(dst, src *os.File, counter *atomic.Int64) {
	buf := make([]byte, 8192)
	for {
		n, err := src.Read(buf)
		if err != nil {
			return
		}
		counter.Add(int64(n))
		_, err = dst.Write(buf[:n])
		if err != nil {
			return
		}
	}
}
func probe(channel string) {
	dst, err := net.Dial("unix", "/b/tmp/rstp/"+channel)
	if err != nil {
		fmt.Println("B", channel, err)
		return
	}
	defer dst.Close()
	src, err := net.Dial("unix", "/a/tmp/rstp/"+channel)
	if err != nil {
		fmt.Println("A", channel, err)
		return
	}
	defer src.Close()
	for i, conn := range []net.Conn{src, dst} {
		target := []net.Conn{dst, src}[i]
		payload := fmt.Sprintf("bench-%d-%s", i, channel)
		conn.SetWriteDeadline(time.Now().Add(time.Second))
		target.SetReadDeadline(time.Now().Add(time.Second))
		_, err = conn.Write([]byte(payload))
		if err != nil {
			fmt.Println(channel, "write", err)
			return
		}
		out := make([]byte, len(payload))
		_, err = io.ReadFull(target, out)
		fmt.Println("RSTP", channel, i, "match", string(out) == payload, err)
	}
}
func waitFor(path string) {
	for i := 0; i < 120; i++ {
		if _, err := os.Stat(path); err == nil {
			return
		}
		time.Sleep(100 * time.Millisecond)
	}
	panic("timeout waiting for " + path)
}

// Only the isolated receiver VM uses this peer. The shared transaction byte
// has the cluster ID in its high nibble and the MMI ID in the low one.
const focusMMI = 8

type displayPeer struct {
	mu                                       sync.Mutex
	conn                                     net.Conn
	state, context, view, focus, transaction byte
	synced                                   bool
	updated                                  time.Time
	wantContext, wantView                    byte
	sent, answered, observed                 int
}

func (d *displayPeer) send(id, kind, context, format, transaction byte) {
	_, err := d.conn.Write([]byte{1, 3, 13, id, 8, kind, context, format, 0, 0, 0, 0, transaction})
	check(err)
}

func displayContext(context byte) bool {
	return context == 176 || context == 32 || context == 48 || context == 16
}

func (d *displayPeer) report() {
	fmt.Printf("FPK display state=%d context=%d view=%d sync=%t focus=%d sent=%d answered=%d observed=%d\n",
		d.state, d.context, d.view, d.synced, d.focus, d.sent, d.answered, d.observed)
}

func (d *displayPeer) receive(id byte, value [8]byte) {
	d.mu.Lock()
	defer d.mu.Unlock()
	kind, context, view, focus := value[0], value[1], value[2]>>4, value[2]&0x0f
	switch id {
	case 3: // MMI display status
		d.state, d.context, d.view, d.focus = kind, context, view, focus
		d.updated = time.Now()
		// The PC peer has no independent status flags. Only read SYNC_PROTOCOL_OK
		// from the original MMI, after it has seen both types of status.
		d.send(2, kind, context, value[2], 0)
		synced := value[6]&2 != 0
		if synced && !d.synced {
			// RUDI needs a LastMode event before it publishes regular requests.
			// A neutral LastMode leaves the current UI selection untouched.
			d.send(0, 0, 0, 0, 0)
		}
		d.synced = synced
		if synced && kind == 3 && context == d.wantContext && view == d.wantView &&
			focus == focusMMI && d.answered == d.sent {
			d.observed = d.sent
		}
		d.report()
	case 11: // No active popups in the PC peer.
		d.send(10, 0, 0, 0, 0)
	case 1:
		if !d.synced {
			return
		}
		switch kind {
		case 1, 9: // New MMI selection or retry, limited to the four PC menus.
			if displayContext(context) && view <= 2 && (focus == 0 || focus == 1 || focus == focusMMI) {
				d.transaction = d.transaction&0xf0 | value[7]&0x0f
				d.send(0, 4, context, value[2], d.transaction)
			}
		case 4: // A response alone is not evidence that the view changed.
			if d.sent > d.answered && value[7]>>4 == d.transaction>>4 &&
				context == d.wantContext && view == d.wantView && focus == focusMMI {
				d.answered = d.sent
				d.report()
			}
		}
	}
}

func (d *displayPeer) control(key string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if !d.synced || time.Since(d.updated) > 4*time.Second {
		return
	}
	if len(key) < 3 {
		return
	}
	view := key[len(key)-1] - '0'
	if view != 1 && view != 2 {
		return
	}
	var context byte
	switch key[:len(key)-1] {
	case "BC":
		context = 176
	case "Audio":
		context = 32
	case "Phone":
		context = 48
	case "Navi":
		context = 16
	default:
		return
	}
	id := (d.transaction>>4)%15 + 1
	d.transaction = id<<4 | d.transaction&0x0f
	d.wantContext, d.wantView = context, view
	d.sent++
	d.send(0, 1, context, view<<4|focusMMI, d.transaction)
	d.report()
}

func (d *displayPeer) wheel() {
	// Input is a private pipe from the host, never a physical serial device.
	keys := bufio.NewScanner(os.Stdin)
	for keys.Scan() {
		d.control(keys.Text())
	}
}

func clusterLink(peer net.Conn, observe string) {
	start := time.Now()
	end := start.Add(25 * time.Second)
	if observe == "diagnose" {
		end = start.Add(150 * time.Second)
	}
	var header [3]byte
	var body [252]byte
	var counter byte
	var initialized bool
	beats, frames, changes := 0, 0, 0
	var last [256][8]byte
	var seen [256]bool
	display := displayPeer{conn: peer}
	if observe == "live" {
		go display.wheel()
	}
	report := func() {
		fmt.Printf("FPK link elapsed=%ds beats=%d data=%d changes=%d\n",
			int(time.Since(start).Seconds()), beats, frames, changes)
	}
	alive := start.Add(12 * time.Second)
	for {
		deadline := alive
		if observe != "live" && deadline.After(end) {
			deadline = end
		}
		check(peer.SetReadDeadline(deadline))
		_, err := io.ReadFull(peer, header[:1])
		if os.IsTimeout(err) && deadline.Equal(end) && time.Now().Before(alive) {
			if beats < 3 || frames == 0 {
				panic("incomplete cluster link")
			}
			report()
			fmt.Println("FPK link observation complete")
			return
		}
		check(err)
		// Complete a frame that began just before the observation ended.
		check(peer.SetDeadline(alive))
		_, err = io.ReadFull(peer, header[1:])
		check(err)
		if header[0] != 1 || header[2] < 3 {
			panic("unsupported cluster header")
		}
		payload := body[:int(header[2])-3]
		_, err = io.ReadFull(peer, payload)
		check(err)
		switch header[1] {
		case 1:
			if initialized || len(payload) != 2 || payload[0] != 1 || payload[1] != 4 {
				panic("unexpected cluster initialization")
			}
			_, err = peer.Write([]byte{1, 4, 4, payload[1]})
			check(err)
			initialized = true
			alive = time.Now().Add(12 * time.Second)
			fmt.Println("FPK link model initialized")
		case 2:
			if !initialized || len(payload) != 1 || payload[0] != counter {
				panic("unexpected cluster heartbeat")
			}
			_, err = peer.Write([]byte{1, 2, 4, counter})
			check(err)
			counter++
			beats++
			alive = time.Now().Add(12 * time.Second)
			report()
		case 3:
			if !initialized || len(payload) != 10 || payload[1] != 8 {
				panic("unsupported cluster data frame")
			}
			id := payload[0]
			value := [8]byte(payload[2:])
			if seen[id] && last[id] != value {
				changes++
			}
			last[id], seen[id] = value, true
			frames++
			display.receive(id, value)
		default:
			panic("unsupported cluster message")
		}
	}
}

func main() {
	if os.Getenv("mmi_rstp") == "receiver" {
		waitFor("/tmp/rstpfpk/kombisync")
		fmt.Println("FPK receiver ready")
		// The initial link reset can close clients attached before INIT.
		waitFor("/tmp/rstpinitframe")
		fmt.Println("FPK peer received INIT")
		peer, err := net.Dial("unix", "/tmp/rstpfpk/kombisync")
		check(err)
		defer peer.Close()
		if os.Getenv("mmi_link_model") == "1" {
			clusterLink(peer, os.Getenv("mmi_observe"))
			return
		}
		check(peer.SetReadDeadline(time.Now().Add(15 * time.Second)))
		total, err := io.Copy(io.Discard, peer)
		if !os.IsTimeout(err) {
			fmt.Println("FPK receiver closed early, bytes", total)
			panic("receiver disconnected before deadline")
		}
		fmt.Println("FPK application bytes received", total)
		if os.Getenv("mmi_observe") == "diagnose" {
			check(peer.SetReadDeadline(time.Now().Add(95 * time.Second)))
			more, err := io.Copy(io.Discard, peer)
			if !os.IsTimeout(err) {
				panic("receiver disconnected during diagnostics")
			}
			fmt.Println("FPK total bytes after 110s", total+more)
			// Keep the socket open through the sender's 120s DSI report.
			check(peer.SetReadDeadline(time.Now().Add(40 * time.Second)))
			_, _ = io.Copy(io.Discard, peer)
		}
		return
	}
	defer captureLog("/dev/logA", "/tmp/A.log").Close()
	defer captureLog("/dev/logB", "/tmp/B.log").Close()
	a, slaveA := openTTY("/dev/rsc0")
	defer slaveA.Close()
	b, slaveB := openTTY("/dev/rsc1")
	defer slaveB.Close()
	var ca, cb atomic.Int64
	time.Sleep(time.Second)
	go bridge(b, a, &ca)
	go bridge(a, b, &cb)
	for i := 0; i < 60 && (ca.Load() == 0 || cb.Load() == 0); i++ {
		time.Sleep(100 * time.Millisecond)
	}
	time.Sleep(500 * time.Millisecond)
	fmt.Println("bytes after INIT", ca.Load(), cb.Load())
	channels := []string{"echo05", "persistence"}
	backend := "persistence"
	if os.Getenv("mmi_rstp") == "fpk" {
		channels = []string{"kombisync"}
		backend = "kombisync"
	}
	for _, ch := range channels {
		probe(ch)
	}
	time.Sleep(time.Second)
	fmt.Println("final bytes", ca.Load(), cb.Load())
	// Observe the real backend separately from the synthetic channel test.
	peer, err := net.Dial("unix", "/b/tmp/rstp/"+backend)
	check(err)
	defer peer.Close()
	buf := make([]byte, 4096)
	check(peer.SetReadDeadline(time.Now().Add(400 * time.Millisecond)))
	n, err := peer.Read(buf)
	if n != 0 || !os.IsTimeout(err) {
		panic("channel not idle before backend start")
	}
	fmt.Println("RSTP idle channel confirmed")
	check(os.WriteFile("/tmp/peer-ready", nil, 0600))
	if os.Getenv("mmi_control") == "silent" {
		waitFor("/tmp/broker-started")
		silent, err := net.Dial("unix", "/a/tmp/rstp/kombisync")
		check(err)
		defer silent.Close()
		fmt.Println("RSTP FPK silent sender connected")
	}
	start := time.Now()
	check(peer.SetReadDeadline(start.Add(10 * time.Second)))
	total, initial := 0, 0
	for {
		n, err = peer.Read(buf)
		if n > 0 {
			if total == 0 {
				fmt.Println("RSTP first traffic ms", time.Since(start).Milliseconds())
			}
			if time.Since(start) < time.Second {
				initial += n
			}
			total += n
		}
		if err != nil {
			if !os.IsTimeout(err) {
				panic("peer closed before observation completed")
			}
			break
		}
	}
	fmt.Println("RSTP bytes first second", initial)
	fmt.Println("RSTP backend bytes received", total)
	fmt.Println("RSTP observation complete")
	check(os.WriteFile("/tmp/probe-done", nil, 0600))
	waitFor("/tmp/stop-relay")
}
