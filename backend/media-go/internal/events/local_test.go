package events

import (
	"bufio"
	"bytes"
	"context"
	"fmt"
	"os"
	"sync"
	"testing"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/twmb/franz-go/pkg/kgo"
	"simplechat/media/internal/jobs"
	"simplechat/media/internal/worker"
)

// TestLocalBroker is the stdin bridge for the isolated pytest installation.
// Only the Kafka transport is replaced. Chat sends the same serialized records,
// and the test broker delivers the worker's committed outbox back to Chat.
func TestLocalBroker(t *testing.T) {
	dsn := os.Getenv("SIMPLECHAT_TEST_MEDIA_BRIDGE")
	if dsn == "" {
		t.Skip("only used by the S3 integration suite")
	}
	db, err := pgxpool.New(t.Context(), dsn)
	if err != nil {
		t.Fatal("invalid test database")
	}
	defer db.Close()
	var ok bool
	if err := db.QueryRow(t.Context(), `SELECT current_database()='media_db' AND current_user='sc_media'
        AND current_setting('simplechat.service')='media'`).Scan(&ok); err != nil || !ok {
		t.Fatal("expected isolated Media database")
	}
	w, err := worker.New()
	if err != nil {
		t.Fatal(err)
	}
	service := &Service{DB: db, Execute: w.Execute, ready: make(jobs.Signal, 1), published: make(jobs.Signal, 1)}
	ctx, cancel := context.WithCancel(t.Context())
	var runners sync.WaitGroup
	runners.Go(func() { service.queue().Run(ctx) })
	defer runners.Wait()
	defer cancel()
	fmt.Println("ready")
	in := bufio.NewScanner(os.Stdin)
	for in.Scan() {
		key, value, found := bytes.Cut(in.Bytes(), []byte{'\t'})
		e, err := decode(&kgo.Record{Topic: commands, Key: key, Value: value})
		if !found || err != nil {
			t.Fatal("invalid test broker record")
		}
		if err = accept(ctx, service, e); err != nil {
			t.Fatal("could not commit test broker record")
		}
		fmt.Println("accepted")
	}
	if err := in.Err(); err != nil {
		t.Fatal(err)
	}
}
