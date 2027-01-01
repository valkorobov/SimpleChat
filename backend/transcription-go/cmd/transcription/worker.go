package main

import (
	"context"
	"log"
	"time"
)

func wait(ctx context.Context, d time.Duration) bool {
	select {
	case <-ctx.Done():
		return false
	case <-time.After(d):
		return true
	}
}

type worker struct {
	*client
	admit func() bool
}

// The Rust server continues decoding an interrupted HTTP request. Recycle
// the whole process group when losing ownership, before accepting another job.
func (w *worker) process(parent context.Context, job lease, renewEvery time.Duration) (outcome, bool) {
	ctx, cancel := context.WithTimeout(parent, 8*time.Minute)
	defer cancel()
	type decoded struct {
		result   outcome
		duration float64
		restart  bool
	}
	done := make(chan decoded, 1)
	start := time.Now()
	go func() {
		if !w.admit() {
			done <- decoded{result: outcome{Error: "deferred"}}
			return
		}
		data, err := w.audio(ctx, job)
		if err != nil {
			// A storage outage never reached TinyASR. Retry the job without
			// reloading the healthy model or delaying unrelated recordings.
			done <- decoded{result: temporary}
			return
		}
		if !w.admit() {
			done <- decoded{result: outcome{Error: "deferred"}}
			return
		}
		result, duration := w.recognize(ctx, data)
		done <- decoded{result: result, duration: duration, restart: result == temporary}
	}()
	renew := time.NewTicker(renewEvery)
	defer renew.Stop()
	for {
		select {
		case <-ctx.Done():
			return temporary, (<-done).restart
		case <-renew.C:
			if !w.ack(ctx, "renew", job, outcome{}) {
				cancel()
				out := <-done
				log.Print("transcription lease unavailable")
				return outcome{}, out.restart
			}
		case out := <-done:
			if out.duration > 0 {
				elapsed := time.Since(start)
				log.Printf("transcription duration_s=%.2f processing_ms=%d rtf=%.3f", out.duration, elapsed.Milliseconds(), elapsed.Seconds()/out.duration)
			}
			return out.result, out.restart
		}
	}
}

// A single serial loop per worker. Chat limits the total across all workers.
func (w *worker) serve(ctx context.Context) {
	for ctx.Err() == nil {
		if !w.admit() {
			wait(ctx, time.Second)
			continue
		}
		job, err := w.claim(ctx)
		if err != nil {
			if ctx.Err() == nil {
				log.Print("cannot claim transcription")
			}
			wait(ctx, 5*time.Second)
			continue
		}
		if job == nil {
			// Even when disabled or draining, a quick 204 must not spin.
			wait(ctx, 500*time.Millisecond)
			continue
		}
		log.Print("transcription claimed")
		result, restart := w.process(ctx, *job, 20*time.Second)
		if ctx.Err() == nil && result != (outcome{}) {
			if !w.ack(ctx, "finish", *job, result) && wait(ctx, time.Second) && !w.ack(ctx, "finish", *job, result) {
				log.Print("transcription completion unavailable")
			} else if result.Error != "" {
				log.Print("transcription outcome=", result.Error)
			} else {
				log.Print("transcription completed")
			}
		}
		if restart {
			return
		}
	}
}
