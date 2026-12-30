package write

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"go.opentelemetry.io/otel/propagation"

	"simplechat/chat-read/shared"
)

// The opt-in suite always provisions its own empty PostgreSQL on loopback.
// It accepts no application DSNs and never connects to an existing database.
func postgres(t *testing.T) (*pgx.Conn, Engine) {
	t.Helper()
	if os.Getenv("SIMPLECHAT_TEST_WRITE_POSTGRES") != "1" {
		t.Skip("set SIMPLECHAT_TEST_WRITE_POSTGRES=1 to run disposable Docker PostgreSQL tests")
	}
	password := uuid.NewString()
	t.Setenv("POSTGRES_PASSWORD", password)
	container, err := exec.Command("docker", "run", "-d", "--rm", "-e", "POSTGRES_PASSWORD", "-e", "POSTGRES_DB=chat_db",
		"-p", "127.0.0.1::5432", "postgres:18-alpine").Output()
	if err != nil {
		t.Fatal(err)
	}
	id := strings.TrimSpace(string(container))
	t.Cleanup(func() {
		if output, err := exec.Command("docker", "stop", "-t", "2", id).CombinedOutput(); err != nil {
			t.Errorf("stopping test PostgreSQL: %v %s", err, output)
		}
	})
	address, err := exec.Command("docker", "port", id, "5432/tcp").Output()
	if err != nil {
		t.Fatal(err)
	}
	dsn := "postgres://postgres:" + password + "@" + strings.TrimSpace(string(address)) + "/chat_db?sslmode=disable"
	ctx := t.Context()
	var admin *pgx.Conn
	for deadline := time.Now().Add(30 * time.Second); time.Now().Before(deadline); time.Sleep(100 * time.Millisecond) {
		admin, err = pgx.Connect(ctx, dsn)
		if err == nil {
			break
		}
	}
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { admin.Close(context.Background()) })
	scripts, err := filepath.Glob("../../../migrations/services/chat/*.sql")
	if err != nil || len(scripts) == 0 {
		t.Fatal("missing Chat migrations", err)
	}
	for _, name := range scripts {
		raw, err := os.ReadFile(name)
		if err != nil {
			t.Fatal(err)
		}
		runSQL(t, admin, string(raw))
	}
	runSQL(t, admin, `CREATE ROLE sc_chat_write;
		GRANT SELECT ON chats,direct_chats,memberships,user_blocks,chat_profiles,messages,
			message_reactions,media_assets,chat_events,chat_event_floors TO sc_chat_write;
		GRANT INSERT,UPDATE ON chat_profiles,messages,media_assets TO sc_chat_write;
		GRANT INSERT,DELETE ON message_reactions TO sc_chat_write;
		GRANT INSERT ON chat_events TO sc_chat_write;
		GRANT UPDATE(last_event_seq) ON chats TO sc_chat_write;
		GRANT UPDATE(hidden) ON memberships TO sc_chat_write;
		GRANT INSERT(topic,key,kind,payload) ON service_outbox TO sc_chat_write;
		LISTEN chat_write_outbox;`)
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		t.Fatal(err)
	}
	probe := &Probe{}
	cfg.ConnConfig.Tracer = probe
	cfg.AfterConnect = func(ctx context.Context, conn *pgx.Conn) error {
		_, err := conn.Exec(ctx, "SET ROLE sc_chat_write; SET simplechat.service='chat'; SET statement_timeout='5s'")
		return err
	}
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	return admin, Engine{Pool: pool, Probe: probe}
}

func runSQL(t *testing.T, conn *pgx.Conn, sql string, args ...any) {
	t.Helper()
	if _, err := conn.Exec(t.Context(), sql, args...); err != nil {
		t.Fatal(err)
	}
}

func assertCount(t *testing.T, conn *pgx.Conn, want int, sql string, args ...any) {
	t.Helper()
	var got int
	if err := conn.QueryRow(t.Context(), sql, args...).Scan(&got); err != nil || got != want {
		t.Fatalf("%s: got %d, %v, want %d", sql, got, err, want)
	}
}

func expect(t *testing.T, engine Engine, cmd Command, want int, code string) map[string]any {
	t.Helper()
	status, body, err := engine.Execute(t.Context(), cmd)
	var app *shared.Error
	if errors.As(err, &app) {
		if app.Status != want || app.Code != code {
			t.Fatalf("%s: got %d %v, want %d %s", cmd.Op, app.Status, err, want, code)
		}
		return nil
	}
	if err != nil || status != want {
		t.Fatalf("%s: got %d %v, want %d", cmd.Op, status, err, want)
	}
	raw, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	var obj map[string]any
	if err := json.Unmarshal(raw, &obj); err != nil {
		t.Fatal(err)
	}
	if code != "" && obj["code"] != code {
		t.Fatalf("expected %s: %s", code, raw)
	}
	return obj
}

func conversation(t *testing.T, conn *pgx.Conn, kind string) Command {
	t.Helper()
	cmd := Command{Op: "send", Actor: a, MembershipID: uuid.NewString(), ChatID: uuid.NewString(), ClientID: uuid.NewString(), Kind: "text", Text: "first"}
	runSQL(t, conn, "INSERT INTO chats(id,kind,title,created_at) VALUES($1,$2,'test',now())", cmd.ChatID, kind)
	runSQL(t, conn, `INSERT INTO memberships(id,account_id,chat_id,hidden)
		VALUES($1,$2,$3,true),(gen_random_uuid(),$4,$3,true)`, cmd.MembershipID, a, cmd.ChatID, b)
	if kind == "direct" {
		runSQL(t, conn, "INSERT INTO direct_chats VALUES($1,$2,$3)", cmd.ChatID, a, b)
	}
	return cmd
}

func TestPostgres(t *testing.T) {
	admin, engine := postgres(t)
	t.Setenv("SIMPLECHAT_FORWARDING", "1")
	runSQL(t, admin, `INSERT INTO chat_profiles(account_id,username,display_name,updated_at)
		VALUES($1,'alice','Alice',now()),($2,'bob','Bob',now())`, a, b)

	t.Run("storage_diagnostics", func(t *testing.T) {
		t.Setenv("SIMPLECHAT_STORAGE_DIAGNOSTICS", "1")
		ctx, values := WithTimings(t.Context())
		conn, err := engine.Pool.Acquire(ctx)
		if err != nil {
			t.Fatal(err)
		}
		defer conn.Release()
		var pid int64
		start := monotonicUS()
		for range 2 {
			err := pgx.BeginFunc(ctx, conn, func(tx pgx.Tx) error {
				return tx.QueryRow(ctx, "SELECT pg_backend_pid()").Scan(&pid)
			})
			if err != nil {
				t.Fatal(err)
			}
		}
		if values["commit_count"] != 2 || pid <= 0 || values["commit_0_pid"] != pid || values["commit_1_pid"] != pid ||
			values["commit_0_ok"] != 1 || values["commit_1_ok"] != 1 || values["commit_0_start_us"] < start ||
			values["commit_0_end_us"] > values["commit_1_start_us"] || values["commit_1_end_us"] > monotonicUS() {
			t.Fatal("invalid COMMIT intervals", values)
		}
	})
	t.Run("concurrent_receipts", func(t *testing.T) {
		cmd := conversation(t, admin, "group")
		type outcome struct {
			status int
			err    error
		}
		ch := make(chan outcome, 12)
		for range cap(ch) {
			go func() {
				status, _, err := engine.Execute(t.Context(), cmd)
				ch <- outcome{status, err}
			}()
		}
		created := 0
		for range cap(ch) {
			got := <-ch
			if got.err != nil {
				t.Fatal(got.err)
			}
			switch got.status {
			case 201:
				created++
			case 200:
			default:
				t.Fatal(got.status)
			}
		}
		if created != 1 {
			t.Fatalf("created %d", created)
		}
		for stage, cost := range engine.Probe.Timings() {
			if cost == 0 {
				t.Fatalf("missing diagnostic for %s", stage)
			}
		}
		ctx, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		if _, err := admin.WaitForNotification(ctx); err != nil {
			t.Fatal(err)
		}
		assertCount(t, admin, 1, "SELECT last_event_seq FROM chats WHERE id=$1", cmd.ChatID)
		assertCount(t, admin, 0, "SELECT count(*) FROM memberships WHERE chat_id=$1 AND hidden", cmd.ChatID)
		assertCount(t, admin, 1, "SELECT count(*) FROM messages WHERE chat_id=$1", cmd.ChatID)
		assertCount(t, admin, 1, "SELECT count(*) FROM chat_events WHERE chat_id=$1", cmd.ChatID)
		assertCount(t, admin, 1, "SELECT count(*) FROM service_outbox WHERE kind='chat.changed' AND key=$1 AND owner='sc_chat'", cmd.ChatID)
		assertCount(t, admin, 1, "SELECT count(*) FROM service_outbox WHERE kind='push.message' AND key=$1 AND owner='sc_chat'", b)
		cmd.Text = "different"
		expect(t, engine, cmd, 409, "idempotency_conflict")
		cmd.MembershipID = uuid.NewString()
		expect(t, engine, cmd, 409, "stale_membership")
	})

	t.Run("trace_is_local_to_each_outbox_transaction", func(t *testing.T) {
		const parent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
		ctx := propagation.TraceContext{}.Extract(t.Context(), propagation.MapCarrier{"traceparent": parent})
		key := uuid.NewString()
		emit := func(tx pgx.Tx) error {
			_, err := tx.Exec(ctx, "INSERT INTO service_outbox(topic,key,kind,payload) VALUES ('chat.events.v1',$1,'user.changed','{}')", key)
			return err
		}
		for _, request := range []context.Context{ctx, t.Context()} {
			if err := WithOutbox(request, engine.Pool, emit); err != nil {
				t.Fatal(err)
			}
		}
		assertCount(t, admin, 1, "SELECT count(*) FROM service_outbox WHERE key=$1 AND traceparent=$2", key, parent)
		assertCount(t, admin, 1, "SELECT count(*) FROM service_outbox WHERE key=$1 AND traceparent IS NULL", key)
		cmd := conversation(t, admin, "group")
		if status, _, err := engine.Execute(ctx, cmd); status != 201 || err != nil {
			t.Fatalf("send: %d %v", status, err)
		}
		assertCount(t, admin, 1, "SELECT count(*) FROM service_outbox WHERE key=$1 AND traceparent=$2", cmd.ChatID, parent)
		assertCount(t, admin, 1, "SELECT count(*) FROM service_outbox WHERE kind='push.message' AND traceparent=$1", parent)
	})

	t.Run("rollback_and_replay", func(t *testing.T) {
		cmd := conversation(t, admin, "direct")
		runSQL(t, admin, "ALTER TABLE chat_events ADD CONSTRAINT fail_append CHECK(false) NOT VALID")
		_, _, err := engine.Execute(t.Context(), cmd)
		runSQL(t, admin, "ALTER TABLE chat_events DROP CONSTRAINT fail_append")
		if err == nil {
			t.Fatal("expected journal failure")
		}
		assertCount(t, admin, 0, "SELECT last_event_seq FROM chats WHERE id=$1", cmd.ChatID)
		assertCount(t, admin, 0, "SELECT count(*) FROM messages WHERE chat_id=$1", cmd.ChatID)
		assertCount(t, admin, 0, "SELECT count(*) FROM service_outbox WHERE key=$1", cmd.ChatID)
		created := expect(t, engine, cmd, 201, "")
		if replay := expect(t, engine, cmd, 200, ""); replay["message_id"] != created["message_id"] {
			t.Fatal("lost original ID")
		}
		runSQL(t, admin, "INSERT INTO user_blocks VALUES($1,$2,now())", a, b)
		expect(t, engine, cmd, 403, "blocked")
		runSQL(t, admin, "DELETE FROM user_blocks")
	})

	t.Run("competing_chats_and_reverse_forwards", func(t *testing.T) {
		left, right := conversation(t, admin, "group"), conversation(t, admin, "group")
		right.ClientID = left.ClientID
		right.Kind, right.Text, right.StickerID = "sticker", "", "moon"
		// Different chat locks must still serialize uses of a client key.
		race := func(x, y Command) map[int]int {
			t.Helper()
			results := make(chan int, 2)
			for _, cmd := range []Command{x, y} {
				go func() {
					status, _, err := engine.Execute(t.Context(), cmd)
					var failure *shared.Error
					if errors.As(err, &failure) && failure.Code == "idempotency_conflict" {
						status = failure.Status
					} else if err != nil {
						t.Errorf("send: %v", err)
					}
					results <- status
				}()
			}
			counts := make(map[int]int)
			for range 2 {
				counts[<-results]++
			}
			return counts
		}
		if got := race(left, right); got[201] != 1 || got[409] != 1 {
			t.Fatal(got)
		}
		assertCount(t, admin, 1, "SELECT sum(last_event_seq) FROM chats WHERE id IN ($1,$2)", left.ChatID, right.ChatID)
		to := func(dest, source Command) Command {
			t.Helper()
			source.ClientID = uuid.NewString()
			id := expect(t, engine, source, 201, "")["message_id"].(string)
			return Command{
				Op: "send", Actor: a, Kind: "forward", ClientID: uuid.NewString(),
				ChatID: dest.ChatID, MembershipID: dest.MembershipID,
				SourceChatID: source.ChatID, SourceMembershipID: source.MembershipID,
				SourceMessageID: id, Version: 1,
			}
		}
		there, back := to(left, right), to(right, left)
		if got := race(there, back); got[201] != 2 {
			t.Fatal(got)
		}
		expect(t, engine, there, 200, "")
		expect(t, engine, back, 200, "")
		assertCount(t, admin, 5, "SELECT sum(last_event_seq) FROM chats WHERE id IN ($1,$2)", left.ChatID, right.ChatID)
	})

	t.Run("membership_after_wait", func(t *testing.T) {
		cmd := conversation(t, admin, "group")
		runSQL(t, admin, "BEGIN")
		defer admin.Exec(context.Background(), "ROLLBACK")
		runSQL(t, admin, "SELECT id FROM chats WHERE id=$1 FOR UPDATE", cmd.ChatID)
		done := make(chan error, 1)
		go func() {
			_, _, err := engine.Execute(t.Context(), cmd)
			done <- err
		}()
		deadline := time.Now().Add(2 * time.Second)
		for {
			var waiting bool
			err := admin.QueryRow(t.Context(), `SELECT EXISTS(SELECT FROM pg_stat_activity
				WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)))`).Scan(&waiting)
			if err != nil {
				t.Fatal(err)
			}
			if waiting {
				break
			}
			if time.Now().After(deadline) {
				t.Fatal("writer did not reach chat lock")
			}
			time.Sleep(10 * time.Millisecond)
		}
		runSQL(t, admin, "DELETE FROM memberships WHERE id=$1", cmd.MembershipID)
		runSQL(t, admin, "COMMIT")
		var app *shared.Error
		if err := <-done; !errors.As(err, &app) || app.Code != "chat_not_found" {
			t.Fatalf("expected authorization failure, got %v", err)
		}
		assertCount(t, admin, 0, "SELECT last_event_seq FROM chats WHERE id=$1", cmd.ChatID)
	})

	t.Run("mentions_replies_and_actions", func(t *testing.T) {
		cmd := conversation(t, admin, "group")
		cmd.Text = "😀 @Bob"
		cmd.Mentions = []Mention{{b, 2, 6}}
		group := engine
		group.Refresh = func(ctx context.Context, ids []string) error {
			if len(ids) != 1 || ids[0] != b {
				t.Fatal(ids)
			}
			// The profile RPC must execute outside the chat transaction.
			_, err := admin.Exec(ctx, "SELECT id FROM chats WHERE id=$1 FOR UPDATE NOWAIT", cmd.ChatID)
			return err
		}
		id := expect(t, group, cmd, 201, "")["message_id"].(string)
		expect(t, engine, cmd, 200, "") // no profile callback on replay
		edit := Command{Op: "edit", MessageID: id, MembershipID: cmd.MembershipID, Actor: a, Version: 1, Text: "@Bob!", Mentions: []Mention{{b, 0, 4}}}
		expect(t, group, edit, 200, "")
		conflict := expect(t, group, edit, 409, "version_conflict")
		if conflict["current"].(map[string]any)["text"] != "@Bob!" {
			t.Fatal(conflict)
		}
		edit.Version = 2
		expect(t, group, edit, 200, "") // unchanged
		reaction := Command{Op: "react", MessageID: id, MembershipID: cmd.MembershipID, Actor: a, Emoji: "heart"}
		expect(t, engine, reaction, 200, "")
		expect(t, engine, reaction, 200, "")
		reaction.Op = "unreact"
		expect(t, engine, reaction, 200, "")
		cmd.ReplyID = id
		cmd.ClientID = uuid.NewString()
		cmd.Kind = "sticker"
		cmd.Mentions = nil
		cmd.Text = ""
		cmd.StickerID = "sun"
		expect(t, engine, cmd, 201, "")
		reaction.Op = "delete"
		expect(t, engine, reaction, 200, "")
		expect(t, engine, reaction, 200, "")
		replayed := expect(t, engine, cmd, 200, "")
		if replayed["reply_to"].(map[string]any)["deleted_at"] == nil {
			t.Fatal("expected deleted target")
		}
		cmd.ClientID = uuid.NewString()
		expect(t, engine, cmd, 409, "reply_target_deleted")
		assertCount(t, admin, 6, "SELECT count(*) FROM chat_events WHERE chat_id=$1", cmd.ChatID)
	})

	t.Run("moderation", func(t *testing.T) {
		cmd := conversation(t, admin, "group")
		id := expect(t, engine, cmd, 201, "")["message_id"].(string)
		other := Command{Op: "edit", Actor: b, MessageID: id, Text: "new", Version: 1}
		if err := admin.QueryRow(t.Context(), "SELECT id::text FROM memberships WHERE account_id=$1 AND chat_id=$2", b, cmd.ChatID).Scan(&other.MembershipID); err != nil {
			t.Fatal(err)
		}
		expect(t, engine, other, 403, "forbidden")
		other.Op = "delete"
		expect(t, engine, other, 403, "forbidden")
		runSQL(t, admin, "UPDATE memberships SET role='admin' WHERE chat_id=$1", cmd.ChatID)
		expect(t, engine, other, 403, "forbidden")
		runSQL(t, admin, "UPDATE memberships SET role='member' WHERE id=$1", cmd.MembershipID)
		expect(t, engine, other, 200, "")
		replay := expect(t, engine, cmd, 200, "")
		if replay["deleted_at"] == nil || replay["text"] != "" {
			t.Fatal("replay exposed deleted message")
		}
		other.Op, other.Emoji = "react", "thanks"
		expect(t, engine, other, 409, "message_deleted")
	})

	t.Run("copy_attachment", func(t *testing.T) {
		source := conversation(t, admin, "group")
		dest := conversation(t, admin, "group")
		source.Kind = "file"
		source.AssetID = uuid.NewString()
		runSQL(t, admin, `INSERT INTO media_assets(id,upload_id,owner_id,chat_id,membership_id,name,kind,
			size,mime,status,created_at,available_at,content_size,has_preview,input_removed,removed)
			VALUES($1,gen_random_uuid(),$2,$3,$4,'test.txt','file',4,'text/plain','ready',now(),now(),4,false,true,false)`,
			source.AssetID, a, source.ChatID, source.MembershipID)
		id := expect(t, engine, source, 201, "")["message_id"].(string)
		source.ClientID = uuid.NewString()
		expect(t, engine, source, 409, "asset_not_ready")
		forward := Command{Op: "send", Actor: a, ChatID: dest.ChatID, MembershipID: dest.MembershipID,
			ClientID: dest.ClientID, Kind: "forward", SourceChatID: source.ChatID, SourceMembershipID: source.MembershipID,
			SourceMessageID: id, Version: 1}
		expect(t, engine, forward, 202, "")
		expect(t, engine, forward, 202, "")
		expect(t, engine, dest, 409, "idempotency_conflict")
		assertCount(t, admin, 1, "SELECT count(*) FROM service_outbox WHERE kind='media.copy' AND owner='sc_chat'")
		assertCount(t, admin, 0, "SELECT count(*) FROM messages WHERE chat_id=$1", dest.ChatID)
		runSQL(t, admin, "UPDATE media_assets SET status='ready' WHERE forward_key=$1", forward.ClientID)
		copied := expect(t, engine, forward, 201, "")
		if copied["attachment"].(map[string]any)["asset_id"] == source.AssetID {
			t.Fatal("reused source asset")
		}
		assertCount(t, admin, 1, "SELECT count(*) FROM messages WHERE origin_chat=$1 AND origin_message=$2 AND forward_author='Alice'", source.ChatID, id)
		expect(t, engine, Command{Op: "delete", MessageID: id, Actor: a, MembershipID: source.MembershipID}, 200, "")
		assertCount(t, admin, 1, "SELECT count(*) FROM service_outbox WHERE kind='media.delete' AND owner='sc_chat' AND key=$1", source.AssetID)
		runSQL(t, admin, "DELETE FROM memberships WHERE id=$1", source.MembershipID)
		expect(t, engine, forward, 200, "")
		forward.ClientID = uuid.NewString()
		expect(t, engine, forward, 404, "message_not_found")
	})
}
