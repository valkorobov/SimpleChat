package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const (
	chatSecret  = "a-private-key-for-the-chat-endpoint"
	filesSecret = "a-separate-key-for-the-files-endpoint"
	jobID       = "9caa74d7-46ec-4dca-914b-30a699015828"
	token       = "7f28fb8c-650f-47dd-a2f0-36afe668abce"
	fakeVoice   = "1234ftypM4A synthetic"
)

var job = lease{jobID, token}

func testClient(t *testing.T, h http.HandlerFunc) *client {
	t.Helper()
	c := newClient(chatSecret, filesSecret)
	s := httptest.NewServer(h)
	t.Cleanup(s.Close)
	t.Cleanup(c.http.CloseIdleConnections)
	c.chat = s.URL + "/chat/"
	c.files = s.URL + "/files/"
	c.asr = s.URL
	return c
}

func TestWorkerPathsAndNoCredentialsToModel(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	var claims, files, recognitions, finishes atomic.Int32
	c := testClient(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.Header.Get("Authorization") != "" || r.Header.Get("Cookie") != "" {
			t.Error("unexpected request")
		}
		key := r.Header.Get("X-Internal-Token")
		switch r.URL.Path {
		case "/chat/claim":
			if key != chatSecret {
				t.Error("wrong claim key")
			}
			if claims.Add(1) > 1 {
				cancel()
				return
			}
			json.NewEncoder(w).Encode(job)
		case "/files/audio":
			files.Add(1)
			var body map[string]string
			if key != filesSecret || json.NewDecoder(r.Body).Decode(&body) != nil || len(body) != 2 ||
				body["job_id"] != jobID || body["lease"] != token || r.Header.Get("Range") != "" {
				t.Error("wrong download contract")
			}
			w.Header().Set("Content-Type", "audio/mp4")
			fmt.Fprint(w, fakeVoice)
		case "/v1/audio/transcriptions":
			recognitions.Add(1)
			if key != "" || r.ParseMultipartForm(1<<20) != nil || len(r.MultipartForm.File) != 1 ||
				len(r.MultipartForm.Value) != 1 || r.FormValue("response_format") != "verbose_json" {
				t.Error("unexpected model request")
				return
			}
			file, header, err := r.FormFile("file")
			if err != nil {
				t.Error(err)
				return
			}
			defer file.Close()
			b, err := io.ReadAll(file)
			if err != nil || string(b) != fakeVoice || header.Filename != "voice.m4a" || header.Header.Get("Content-Type") != "audio/mp4" {
				t.Error("bad multipart file")
			}
			fmt.Fprint(w, `{"text":"  Пример. ","duration":2}`)
		case "/chat/finish":
			var body map[string]string
			if key != chatSecret || json.NewDecoder(r.Body).Decode(&body) != nil || len(body) != 3 ||
				body["text"] != "Пример." || body["job_id"] != jobID || body["lease"] != token {
				t.Error("invalid finish request")
			}
			if finishes.Add(1) == 1 {
				w.WriteHeader(503)
			} else {
				w.WriteHeader(204)
			}
		default:
			t.Error("unexpected endpoint")
		}
	})
	w := worker{client: c, admit: func() bool { return true }}
	w.serve(ctx)
	if claims.Load() != 2 || files.Load() != 1 || recognitions.Load() != 1 || finishes.Load() != 2 {
		t.Error("lost finish acknowledgment should only repeat the completion")
	}
}

func TestNoReleasesWhileAnotherWorkerOwnsLease(t *testing.T) {
	started := make(chan struct{})
	exited := make(chan struct{})
	var renewals atomic.Int32
	c := testClient(t, func(w http.ResponseWriter, r *http.Request) {
		defer r.Body.Close()
		switch r.URL.Path {
		case "/files/audio":
			w.Header().Set("Content-Type", "audio/mp4")
			fmt.Fprint(w, fakeVoice)
		case "/v1/audio/transcriptions":
			io.Copy(io.Discard, r.Body)
			close(started)
			select {
			case <-r.Context().Done():
			case <-time.After(2 * time.Second):
				t.Error("lost lease failed to cancel model request")
			}
			close(exited)
		case "/chat/renew":
			var body map[string]string
			if r.Header.Get("X-Internal-Token") != chatSecret || json.NewDecoder(r.Body).Decode(&body) != nil || len(body) != 2 ||
				body["job_id"] != jobID || body["lease"] != token {
				t.Error("renewal should not contain a result")
			}
			select {
			case <-started:
				if renewals.Add(1) > 1 {
					w.WriteHeader(404)
					return
				}
			default:
			}
			w.WriteHeader(204)
		default:
			t.Error("unexpected endpoint")
		}
	})
	w := worker{client: c, admit: func() bool { return true }}
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	result, restart := w.process(ctx, job, 5*time.Millisecond)
	if result != (outcome{}) || !restart || renewals.Load() < 2 {
		t.Fatal("expected cancelled outcome and a server restart")
	}
	select {
	case <-exited:
	case <-ctx.Done():
		t.Error("request not cancelled")
	}
}

func TestPauseWhenPressureRises(t *testing.T) {
	for _, initial := range []bool{false, true} {
		var downloads atomic.Int32
		c := testClient(t, func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/files/audio" {
				t.Error("must not recognize while paused")
			}
			downloads.Add(1)
			w.Header().Set("Content-Type", "audio/mp4")
			fmt.Fprint(w, fakeVoice)
		})
		w := worker{client: c, admit: func() bool { return initial && downloads.Load() == 0 }}
		result, restart := w.process(t.Context(), job, time.Second)
		if result.Error != "deferred" || restart || (downloads.Load() == 1) != initial {
			t.Fatal("lease must be deferred without spending a recognition attempt")
		}
	}
}

func TestOnlyRestartModelForRecognitionFailure(t *testing.T) {
	for _, deliveryDown := range []bool{true, false} {
		var modelCalled atomic.Bool
		c := testClient(t, func(w http.ResponseWriter, r *http.Request) {
			switch r.URL.Path {
			case "/files/audio":
				if deliveryDown {
					w.WriteHeader(http.StatusServiceUnavailable)
					return
				}
				w.Header().Set("Content-Type", "audio/mp4")
				fmt.Fprint(w, fakeVoice)
			case "/v1/audio/transcriptions":
				modelCalled.Store(true)
				w.WriteHeader(http.StatusServiceUnavailable)
			default:
				t.Error("unexpected endpoint")
			}
		})
		w := worker{client: c, admit: func() bool { return true }}
		result, restart := w.process(t.Context(), job, time.Second)
		if result != temporary || modelCalled.Load() == deliveryDown || restart == deliveryDown {
			t.Errorf("deliveryDown=%v, result=%v, modelCalled=%v, restart=%v",
				deliveryDown, result, modelCalled.Load(), restart)
		}
	}
}

func TestClaimAndDownloadFailClosed(t *testing.T) {
	for _, tt := range []struct {
		status               int
		typ, length, payload string
	}{
		{200, "audio/mp4", "4194304", fakeVoice},
		{200, "audio/mp4", "200", fakeVoice},
		{200, "audio/mp4", "", "x"},
		{200, "text/plain", "", fakeVoice},
		{206, "audio/mp4", "", fakeVoice},
		{307, "audio/mp4", "", fakeVoice},
		{404, "audio/mp4", "", fakeVoice},
		{503, "audio/mp4", "", fakeVoice},
	} {
		c := testClient(t, func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/redirect" {
				t.Error("followed a credentialed redirect")
			}
			w.Header().Set("Content-Type", tt.typ)
			if tt.length != "" {
				w.Header().Set("Content-Length", tt.length)
			}
			w.Header().Set("Location", "/redirect")
			w.WriteHeader(tt.status)
			fmt.Fprint(w, tt.payload)
		})
		if data, err := c.audio(t.Context(), job); err == nil || data != nil {
			t.Error("unexpected audio")
		}
		if job, err := c.claim(t.Context()); err == nil || job != nil {
			t.Error("unexpected claim")
		}
	}
}

func TestInvalidOrSilentRecording(t *testing.T) {
	for _, tc := range []struct {
		status   int
		payload  string
		expected outcome
	}{
		{200, `{"text":"  ","duration":2}`, outcome{}},
		{200, `{"text":"a","duration":302}`, invalid},
		{200, `{"text":"a\u0000","duration":1}`, invalid},
		{200, `{"text":"` + strings.Repeat("x", maxText+1) + `","duration":300}`, invalid},
		{200, `{"text":"a","duration":1}` + strings.Repeat(" ", 1<<20), temporary},
		{400, `{}`, invalid},
		{500, `{}`, temporary},
		{200, `{}`, temporary},
	} {
		c := testClient(t, func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(tc.status)
			fmt.Fprint(w, tc.payload)
		})
		result, _ := c.recognize(t.Context(), []byte(fakeVoice))
		if tc.expected == (outcome{}) {
			if result.Text == nil || *result.Text != "" || result.Error != "" {
				t.Error("silence is a valid result")
			}
		} else if result != tc.expected {
			t.Error("unexpected ASR classification")
		}
	}
	if result, _ := newClient("", "").recognize(t.Context(), bytes.Repeat([]byte{0}, 24)); result != invalid {
		t.Error("unexpected file format")
	}
}

// Opt-in smoke test inside the runtime image against a local test M4A.
func TestTinyASR(t *testing.T) {
	path := os.Getenv("TEST_TINYASR_CLIP")
	if path == "" {
		t.Skip("requires isolated TinyASR runtime")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal("missing fixture")
	}
	ctx, cancel := context.WithTimeout(t.Context(), 9*time.Minute)
	defer cancel()
	c := newClient("", "")
	w := worker{c, func() bool { return false }}
	exited := make(chan struct{})
	go func() {
		w.supervise(ctx)
		close(exited)
	}()
	defer func() { cancel(); <-exited }()
	for !c.ready(ctx) {
		select {
		case <-exited:
			t.Fatal("TinyASR failed to start")
		case <-ctx.Done():
			t.Fatal("timeout")
		case <-time.After(100 * time.Millisecond):
		}
	}
	out, duration := c.recognize(ctx, data)
	if out.Text == nil || out.Error != "" || duration <= 0 {
		t.Fatal("recognition failed")
	}
	t.Logf("duration=%.2f, empty=%v", duration, *out.Text == "")
}
