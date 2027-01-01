package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestCgroupAndHostSignals(t *testing.T) {
	for _, quota := range []string{"max 100000", "", "0 0", "80000 100000", "75000 bad", "-1 100000", "75000 100000 2"} {
		if withinQuota([]byte(quota)) {
			t.Errorf("accepted unavailable or excessive quota %q", quota)
		}
	}
	if !withinQuota([]byte("75000 100000\n")) || !withinQuota([]byte("10000 20000")) {
		t.Fatal("valid quota rejected")
	}
	for _, bad := range []string{"cpu0 1 1 1 1 1 1 1 1", "cpu 1 2 3", "cpu 1 2 3 4 5 6 seven 8"} {
		if _, ok := cpuCounters([]byte(bad)); ok {
			t.Error("malformed CPU statistics")
		}
	}
	cpu, ok := cpuCounters([]byte("cpu  1 2 3 4 5 6 7 8 9 10\ncpu0 10 5 1 0"))
	if !ok || cpu.total != 36 || cpu.idle != 4 {
		t.Error("incorrect CPU sample")
	}
}

func TestPressureWindowAndHysteresis(t *testing.T) {
	var w window
	cpu := counters{}
	sample := func(busy uint64) bool {
		cpu.total += 100
		cpu.idle += 100 - busy
		return w.allow(cpu)
	}
	for i := 0; i < 10; i++ {
		if sample(70) {
			t.Error("allowed before warmup")
		}
	}
	if !sample(70) {
		t.Fatal("unexpected pause at threshold")
	}
	if sample(80) || !w.blocked {
		t.Fatal("must pause above 70%")
	}
	for i := 0; i < 11; i++ {
		if sample(55) {
			t.Error("resumed before crossing low watermark")
		}
	}
	if !sample(50) || w.blocked {
		t.Error("expected resumption")
	}
}

func TestModelIsolation(t *testing.T) {
	t.Setenv("SIMPLECHAT_TRANSCRIPTION_RPC_KEY", chatSecret)
	dir := t.TempDir()
	path := filepath.Join(dir, "check")
	if err := os.WriteFile(path, []byte("abc"), 0600); err != nil {
		t.Fatal(err)
	}
	if !verified(path, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad") || verified(path, "bad") {
		t.Fatal("model verification failed")
	}
	cmd := modelProcess(dir)
	if cmd.Dir != dir || !cmd.SysProcAttr.Setpgid || len(cmd.Env) != 2 || strings.Contains(strings.Join(cmd.Env, ":"), chatSecret) {
		t.Fatal("unsafe model environment")
	}
}
