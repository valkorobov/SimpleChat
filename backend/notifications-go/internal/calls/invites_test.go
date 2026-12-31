package calls

import (
	"context"
	"crypto/ecdh"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"net/http"
	"reflect"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"

	"simplechat/notifications/internal/push"
)

const (
	ringPath        = "/internal/web-push/ring"
	groupPath       = "/internal/calls/group-invite"
	claimPath       = "/internal/calls/web-push-claim"
	verifyGroupPath = "/internal/calls/group-verify"
)

func (f *fixture) invitation() invitation {
	now := time.Now().UTC()
	return invitation{Account: f.account, Call: uuid.New(), Started: now.Add(-time.Second), Expires: now.Add(time.Minute), Media: "audio"}
}

func (f *fixture) addWeb(t *testing.T, mode string) device {
	t.Helper()
	d := device{ID: uuid.New(), SID: uuid.New()}
	key, err := ecdh.P256().GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	sub := push.Subscription{
		Endpoint: "https://fcm.googleapis.com/" + d.ID.String(),
		Auth:     "AAAAAAAAAAAAAAAAAAAAAA", P256dh: base64.RawURLEncoding.EncodeToString(key.PublicKey().Bytes()),
	}
	sealed := f.h.Seal(sub.Encode(), append([]byte("web:"), d.ID[:]...))
	f.exec(t, `INSERT INTO push_devices (id,account_id,session_id,channel,web_mode,web_key_id,digest,ciphertext,bound_at,web_call_since,web_message_since)
   VALUES($1,$2,$3,'web',$4,'current',$5,$6,$7,$7,$7)`, d.ID, f.account, d.SID, mode, sub.Digest(), sealed, time.Now().Add(-time.Minute))
	f.exec(t, "INSERT INTO web_push_state(session_id,revision) VALUES ($1,'r1')", d.SID)
	return d
}

func TestNoProvidersSkipRingingAndGroupInvites(t *testing.T) {
	f := setup(t)
	t.Setenv("SIMPLECHAT_WEB_CALL_PUSH", "1")
	t.Setenv("SIMPLECHAT_CALL_ACTIVITIES", "1")
	mux := http.NewServeMux()
	wait := Register(t.Context(), mux, f.h.Service)
	f.handler = f.h.Handler(mux)
	req := groupInvite{Room: uuid.New(), Sender: uuid.New(), Account: f.account, Job: uuid.New()}
	f.request(t, "POST", groupPath, identityKey, req, 403)
	f.request(t, "POST", groupPath, callsKey, map[string]uuid.UUID{
		"room_id": req.Room, "sender": req.Sender, "account_id": req.Account, "job_id": req.Job,
	}, 422)
	f.request(t, "POST", groupPath, callsKey, req, 204)
	f.request(t, "POST", ringPath, callsKey, f.invitation(), 204)
	f.request(t, "PUT", activityPath+uuid.NewString(), "ios", registration(), 503)
	wait()
	if f.checks.Load() != 0 {
		t.Fatal("attempted delivery without providers")
	}
}

func TestRingRejectsStaleAndBusyRequests(t *testing.T) {
	f := setup(t)
	f.h.rings <- struct{}{} // A full queue must never block the caller.
	req := f.invitation()
	f.request(t, "POST", ringPath, identityKey, req, 403)
	f.request(t, "POST", ringPath, callsKey, req, 503)
	f.h.enabledWeb = false
	f.request(t, "POST", ringPath, callsKey, req, 204)
	f.h.enabledWeb = true
	req.Started = time.Now().Add(-2 * time.Hour)
	f.request(t, "POST", ringPath, callsKey, req, 204)
	req = f.invitation()
	req.Expires = time.Now()
	f.request(t, "POST", ringPath, callsKey, req, 204)
	req.Media = "text"
	f.request(t, "POST", ringPath, callsKey, req, 422)
	if f.checks.Load() != 0 {
		t.Fatal("attempted delivery for dropped request")
	}
}

func TestCallWorkerDeadlineReleasesSlot(t *testing.T) {
	f := setup(t)
	if !f.h.start(f.h.rings, 10*time.Millisecond, func(ctx context.Context) {
		<-ctx.Done()
		if ctx.Err() != context.DeadlineExceeded {
			t.Error("wrong cause for timeout")
		}
	}) {
		t.Fatal("could not start delivery")
	}
	f.h.pending.Wait()
	if len(f.h.rings) != 0 {
		t.Fatal("expired delivery held the slot")
	}
}

func TestIncomingRetryUsesNewClaimAndBoundedTTL(t *testing.T) {
	f := postgres(t)
	d := f.addWeb(t, "full")
	req := f.invitation()
	caller := "Alice https://example.test/secret"
	p := permit{Job: uuid.New(), Retry: uuid.New(), Caller: &caller, Expires: time.Now().UTC().Add(10 * time.Second), Media: "video"}
	var claims atomic.Int32
	f.on(t, claimPath, func(input map[string]any) any {
		var retry any
		if claims.Add(1) > 1 {
			retry = p.Retry.String()
		}
		if !reflect.DeepEqual(input, map[string]any{
			"account_id": f.account.String(), "session_id": d.SID.String(), "call_id": req.Call.String(),
			"binding_id": d.ID.String(), "detailed": true, "retry_token": retry,
		}) {
			t.Error("claim was not bound to the invitation and retry")
		}
		return p
	})
	sent := 0
	f.h.web = mockWeb(func(ctx context.Context, sub push.Subscription, key string, body push.Payload, ttl int) push.Outcome {
		end, ok := ctx.Deadline()
		if !ok || time.Until(end) > 3*time.Second || ttl <= 0 || ttl > 10 || key != "current" || sub.Endpoint != "https://fcm.googleapis.com/"+d.ID.String() {
			t.Error("wrong provider parameters")
		}
		if !reflect.DeepEqual(body, push.Payload{
			"v": 1, "kind": "incoming_call", "job_id": p.Job, "binding_id": d.ID, "call_id": req.Call,
			"requested_media": "video", "revision": "r1", "expires_at": p.Expires.Format("2006-01-02T15:04:05.000000-07:00"),
			"title": "Входящий видеозвонок", "body": "Alice",
		}) {
			t.Error("wrong incoming call payload")
		}
		sent++
		if sent == 1 {
			return push.Outcome{Error: "web_busy", Retry: true}
		}
		return push.Outcome{}
	})
	f.request(t, "POST", ringPath, callsKey, req, 204)
	if sent != 2 || claims.Load() != 2 || f.checks.Load() != 2 {
		t.Fatal("retry must reacquire both authorizations")
	}
	f.checkDB(t, "SELECT NOT EXISTS(SELECT FROM push_jobs)")
}

func TestIncomingRechecksBindingAndExpiryAfterClaim(t *testing.T) {
	f := postgres(t)
	d := f.addWeb(t, "full")
	req := f.invitation()
	var claims atomic.Int32
	f.on(t, claimPath, func(input map[string]any) any {
		p := permit{Job: uuid.New(), Retry: uuid.New(), Expires: req.Expires, Media: "audio"}
		switch claims.Add(1) {
		case 1:
			f.exec(t, "UPDATE push_devices SET web_mode='hidden'")
		case 2:
			f.exec(t, "UPDATE web_push_state SET revision='r2'")
		case 3:
			p.Expires = time.Now().Add(-time.Second)
		case 4:
			return nil
		case 5:
			f.exec(t, "UPDATE push_devices SET web_call_since=NULL")
		}
		return p
	})
	for _, want := range []string{"changed", "changed", "expired", "suppressed", "changed", "disabled"} {
		if got := f.h.send(t.Context(), req, d); got != want {
			t.Fatalf("got %s, want %s", got, want)
		}
	}
	f.revoked.Store(true)
	if got := f.h.send(t.Context(), req, d); got != "revoked" || claims.Load() != 5 {
		t.Fatal("revoked session claimed a call")
	}
}

func TestIncomingTimeoutAndLateInvalidation(t *testing.T) {
	f := postgres(t)
	d := f.addWeb(t, "hidden")
	req := f.invitation()
	f.on(t, claimPath, func(input map[string]any) any {
		if input["detailed"] != false {
			t.Error("hidden mode requested caller details")
		}
		caller := "Private"
		return permit{Job: uuid.New(), Retry: uuid.New(), Caller: &caller, Expires: req.Expires, Media: "video"}
	})
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	sent := 0
	f.h.web = mockWeb(func(call context.Context, _ push.Subscription, _ string, body push.Payload, ttl int) push.Outcome {
		if body["title"] != nil || body["body"] != nil || ttl != 15 {
			t.Error("hidden display or TTL violated")
		}
		sent++
		switch sent {
		case 1:
			cancel()
			<-call.Done()
		case 2:
			f.exec(t, "UPDATE web_push_state SET revision='r2'")
		}
		return push.Outcome{Error: "gone", Invalid: true}
	})
	if got := f.h.send(ctx, req, d); got != "timeout" {
		t.Fatalf("cancelled push: %s", got)
	}
	f.checkDB(t, "SELECT EXISTS(SELECT FROM push_devices)")
	if got := f.h.send(t.Context(), req, d); got != "expired_subscription" {
		t.Fatal(got)
	}
	f.checkDB(t, "SELECT EXISTS(SELECT FROM push_devices JOIN web_push_state USING(session_id) WHERE revision='r2')")
	if got := f.h.send(t.Context(), req, d); got != "expired_subscription" {
		t.Fatal(got)
	}
	f.checkDB(t, "SELECT NOT EXISTS(SELECT FROM push_devices) AND revision<>'r2' FROM web_push_state")
}

func TestGroupInvitationNeutralAndReverified(t *testing.T) {
	f := postgres(t)
	d := f.addWeb(t, "full")
	id := uuid.New()
	raw := []byte("synthetic-token-for-group-invite")
	f.exec(t, `INSERT INTO push_devices (id,account_id,session_id,digest,ciphertext,bound_at)
     VALUES($1,$2,$3,$4,$5,$6)`, id, f.account, f.session, id[:], f.h.Seal(raw, id[:]), time.Now().Add(-time.Minute))
	membership := uuid.New()
	req := groupInvite{Room: uuid.New(), Sender: uuid.New(), Account: f.account, Member: &membership, Job: uuid.New()}
	var verifies atomic.Int32
	f.on(t, verifyGroupPath, func(body map[string]any) any {
		if !reflect.DeepEqual(body, map[string]any{"room_id": req.Room.String(), "sender": req.Sender.String(),
			"account_id": req.Account.String(), "membership_id": membership.String(), "job_id": req.Job.String()}) {
			t.Error("incomplete host/membership verification")
		}
		return verifies.Add(1) <= 2
	})
	sent := 0
	f.h.web = mockWeb(func(_ context.Context, _ push.Subscription, key string, p push.Payload, ttl int) push.Outcome {
		sent++
		if key != "current" || ttl != 30 || !reflect.DeepEqual(p, push.Payload{
			"kind": "room", "room_id": req.Room, "binding_id": d.ID, "job_id": req.Job, "revision": "r1", "v": 1,
		}) {
			t.Error("unexpected Web invitation content")
		}
		return push.Outcome{}
	})
	f.request(t, "POST", groupPath, callsKey, req, 204)
	f.request(t, "POST", groupPath, callsKey, req, 204) // host rights revoked
	if verifies.Load() != 3 || f.checks.Load() != 3 || sent != 1 || len(f.apns.messages) != 1 {
		t.Fatal("invitation authorization was not checked per device")
	}
	if f.apns.token != hex.EncodeToString(raw) || !reflect.DeepEqual(f.apns.messages[0], push.Payload{
		"kind": "room", "room_id": req.Room, "aps": map[string]any{"alert": map[string]string{
			"title": "SimpleChat", "body": "Приглашение в групповой звонок",
		}},
	}) {
		t.Fatal("unexpected APNs invitation content")
	}
	f.checkDB(t, "SELECT NOT EXISTS(SELECT FROM push_jobs)")
}

func TestGroupSettingsChangedDuringAuthorization(t *testing.T) {
	f := postgres(t)
	f.addWeb(t, "full")
	var verifies atomic.Int32
	f.on(t, verifyGroupPath, func(map[string]any) any {
		if verifies.Add(1) == 1 {
			f.exec(t, "UPDATE web_push_state SET revision='r2'")
		} else {
			f.exec(t, "UPDATE push_devices SET web_message_since=NULL")
		}
		return true
	})
	req := groupInvite{Room: uuid.New(), Sender: uuid.New(), Account: f.account, Job: uuid.New()}
	for range 3 {
		f.request(t, "POST", groupPath, callsKey, req, 204)
	}
	if verifies.Load() != 2 {
		t.Fatal("disabled registration received an invitation")
	}
}
