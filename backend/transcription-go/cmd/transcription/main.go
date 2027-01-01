package main

import (
	"context"
	"crypto/sha256"
	"fmt"
	"io"
	"log"
	"os"
	"os/exec"
	"os/signal"
	"regexp"
	"syscall"
	"time"
)

const (
	model = "/models/en-ru-uk.tzf.gz"
	vad   = "/models/silero_vad.onnx.gz"
)

func verified(path, digest string) bool {
	f, err := os.Open(path)
	if err != nil {
		return false
	}
	defer f.Close()
	h := sha256.New()
	_, err = io.Copy(h, f)
	return err == nil && fmt.Sprintf("%x", h.Sum(nil)) == digest
}

func modelProcess(dir string) *exec.Cmd {
	cmd := exec.Command("/usr/bin/nice", "-n", "10", "/usr/local/bin/tinyasr-server",
		"--bind", "127.0.0.1", "--port", "8765", "--model", model, "--vad", vad,
		"--threads", "1", "--beam", "1", "--lang", "ru", "--max-body-mb", "5",
		"--max-hotwords", "0", "--log", "/dev/null")
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Dir = dir
	// Exclude worker secrets and inherited service, network and model options.
	cmd.Env = []string{"TMPDIR=" + dir, "PATH=/usr/local/bin:/usr/bin:/bin"}
	return cmd
}

func (w *worker) supervise(parent context.Context) {
	dir, err := os.MkdirTemp("/tmp", "asr-")
	if err != nil {
		log.Print("cannot create ASR temp directory")
		return
	}
	defer os.RemoveAll(dir)
	cmd := modelProcess(dir)
	if cmd.Start() != nil {
		log.Print("cannot start TinyASR")
		return
	}
	ctx, cancel := context.WithCancel(parent)
	exited := make(chan struct{})
	go func() {
		cmd.Wait()
		cancel()
		close(exited)
	}()
	defer func() {
		cancel()
		// Kill any in-flight conversion even if the Rust server died first.
		syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		<-exited
	}()
	start := time.Now()
	for !w.ready(ctx) {
		if time.Since(start) > 45*time.Second || !wait(ctx, 250*time.Millisecond) {
			return
		}
	}
	log.Print("TinyASR ready")
	if os.Getenv("SIMPLECHAT_VOICE_TRANSCRIPTION") == "0" {
		// Preflight only. Chat has not enabled the claim endpoint yet.
		log.Print("claims disabled")
		<-ctx.Done()
		return
	}
	w.serve(ctx)
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "-healthcheck" {
		if _, ok := sampleHost(); !ok || !newClient("", "").ready(context.Background()) {
			os.Exit(1)
		}
		return
	}
	chat, files := os.Getenv("SIMPLECHAT_TRANSCRIPTION_RPC_KEY"), os.Getenv("SIMPLECHAT_TRANSCRIPTION_FILES_RPC_KEY")
	valid := regexp.MustCompile(`^[!-~]{32,}$`)
	flag := os.Getenv("SIMPLECHAT_VOICE_TRANSCRIPTION")
	if (flag != "1" && flag != "0") || !valid.MatchString(chat) || !valid.MatchString(files) || chat == files {
		log.Fatal("invalid transcription configuration")
	}
	if !verified(model, "958637b6342deec87e18c991a19368440772367447c94f438f2d05c27f0515cf") ||
		!verified(vad, "4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13") {
		log.Fatal("invalid model or VAD checksum")
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	var g gate
	go g.monitor(ctx)
	w := worker{client: newClient(chat, files), admit: g.open}
	defer w.http.CloseIdleConnections()
	for ctx.Err() == nil {
		w.supervise(ctx)
		if ctx.Err() == nil {
			log.Print("restarting TinyASR")
			wait(ctx, 5*time.Second)
		}
	}
}
