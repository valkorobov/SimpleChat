package main

import (
	"bytes"
	"context"
	"log"
	"os"
	"strconv"
	"sync/atomic"
	"time"
)

type counters struct {
	total, idle uint64
}

func cpuCounters(data []byte) (counters, bool) {
	line, _, _ := bytes.Cut(data, []byte{'\n'})
	fields := bytes.Fields(line)
	if len(fields) < 9 || string(fields[0]) != "cpu" {
		return counters{}, false
	}
	var sample counters
	// user, nice, system, idle, iowait, irq, softirq, steal. Guest time
	// is already included in user/nice. Treat iowait as pressure too.
	for index, field := range fields[1:9] {
		value, err := strconv.ParseUint(string(field), 10, 64)
		if err != nil {
			return counters{}, false
		}
		sample.total += value
		if index == 3 {
			sample.idle = value
		}
	}
	return sample, sample.total > 0
}

func withinQuota(data []byte) bool {
	fields := bytes.Fields(data)
	if len(fields) != 2 {
		return false
	}
	quota, err := strconv.ParseInt(string(fields[0]), 10, 64)
	period, other := strconv.ParseInt(string(fields[1]), 10, 64)
	return err == nil && other == nil && quota > 0 && period > 0 && float64(quota)/float64(period) <= 0.75
}

func sampleHost() (counters, bool) {
	quota, err := os.ReadFile("/sys/fs/cgroup/cpu.max")
	if err != nil || !withinQuota(quota) {
		return counters{}, false
	}
	data, err := os.ReadFile("/proc/stat")
	if err != nil {
		return counters{}, false
	}
	return cpuCounters(data)
}

type window struct {
	history [10]counters
	next    int
	blocked bool
}

// Warm up for ten seconds. Once overloaded, require a full ten-second
// window below the low watermark before acquiring the next lease.
func (w *window) allow(sample counters) bool {
	first := w.history[w.next]
	w.history[w.next] = sample
	w.next = (w.next + 1) % len(w.history)
	if first.total == 0 || sample.total <= first.total || sample.idle < first.idle {
		return false
	}
	total, idle := sample.total-first.total, sample.idle-first.idle
	if idle > total {
		return false
	}
	busy := float64(total-idle) / float64(total)
	if busy > 0.70 {
		*w = window{blocked: true}
	} else if busy < 0.55 {
		w.blocked = false
	}
	return !w.blocked
}

type gate struct {
	until atomic.Int64
}

func (g *gate) open() bool {
	return g.until.Load() > time.Now().UnixNano()
}

func (g *gate) monitor(ctx context.Context) {
	timer := time.NewTicker(time.Second)
	defer timer.Stop()
	var w window
	last := ""
	for {
		current, ok := sampleHost()
		reason := "sampling"
		if !ok {
			w = window{}
			reason = "cpu.max or /proc/stat unavailable, or quota above 0.75 core"
		} else if w.allow(current) {
			reason = "ready"
		} else if w.blocked {
			reason = "host busy"
		}
		if reason == "ready" {
			g.until.Store(time.Now().Add(3 * time.Second).UnixNano())
		} else {
			g.until.Store(0)
		}
		if last != reason {
			log.Printf("admission: %s", reason)
			last = reason
		}
		select {
		case <-ctx.Done():
			return
		case <-timer.C:
		}
	}
}
