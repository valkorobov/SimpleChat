package calls

import (
	"reflect"
	"slices"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"

	"simplechat/notifications/internal/push"
)

const (
	activityPath       = "/v1/notifications/call-activities/"
	changedPath        = "/internal/calls/activity-changed"
	verifyActivityPath = "/internal/calls/activity-verify"
	tokenA             = "00112233445566778899aabbccddeeff"
	tokenB             = "112233445566778899aabbccddeeff00"
)

func registration() map[string]any {
	return map[string]any{"room_id": uuid.New(), "endpoint_id": uuid.New(), "seat_id": uuid.New(), "version": 2, "token": tokenA}
}

func TestActivityValidationAndIOSOnly(t *testing.T) {
	f := setup(t)
	path := activityPath + uuid.NewString()
	f.request(t, "PUT", path, "web", registration(), 403)
	f.request(t, "DELETE", path, "web", nil, 403)
	f.request(t, "PUT", activityPath+"invalid", "ios", registration(), 422)
	for _, v := range []any{0, -1, int64(1 << 53), "1", nil} {
		data := registration()
		data["version"] = v
		f.request(t, "PUT", path, "ios", data, 422)
	}
	for _, token := range []string{"", "0011", "bad-token", "aa" + tokenA[:31]} {
		data := registration()
		data["token"] = token
		f.request(t, "PUT", path, "ios", data, 422)
	}
	f.h.enabledActivity = false
	f.request(t, "PUT", path, "ios", registration(), 503)
	f.request(t, "POST", changedPath, identityKey, map[string]any{"seats": []uuid.UUID{uuid.New()}}, 403)
	f.request(t, "POST", changedPath, callsKey, map[string]any{"seats": []uuid.UUID{}}, 422)
	f.request(t, "POST", changedPath, callsKey, map[string]any{"seats": make([]uuid.UUID, 25)}, 422)
	f.request(t, "POST", changedPath, callsKey, map[string]any{"seats": []uuid.UUID{uuid.New()}}, 204)
	if f.checks.Load() != 0 {
		t.Fatal("unexpected session check")
	}
}

func TestActivityVersionsApprovalAndEnd(t *testing.T) {
	f := postgres(t)
	path := activityPath + uuid.NewString()
	data := registration()
	seats := map[string]any{"seats": []any{data["seat_id"]}}
	actor := map[string]any{
		"session_id": f.session.String(), "account_id": f.account.String(), "room_id": data["room_id"].(uuid.UUID).String(),
		"endpoint_id": data["endpoint_id"].(uuid.UUID).String(), "seat_id": data["seat_id"].(uuid.UUID).String(),
	}
	var state atomic.Pointer[admission]
	f.on(t, verifyActivityPath, func(input map[string]any) any {
		if !reflect.DeepEqual(input, actor) {
			t.Error("wrong seat owner in activity verification")
		}
		return state.Load()
	})
	put := func(version int, token string, want int) {
		t.Helper()
		data["version"], data["token"] = version, token
		f.request(t, "PUT", path, "ios", data, want)
	}
	change := func() { t.Helper(); f.request(t, "POST", changedPath, callsKey, seats, 204) }
	put(2, tokenA, 404)
	expires := time.Now().UTC().Truncate(time.Second).Add(2 * time.Minute)
	state.Store(&admission{Status: "waiting", Expires: expires})
	f.revoked.Store(true)
	put(2, tokenA, 401)
	f.revoked.Store(false)
	put(2, tokenA, 204)
	put(2, tokenA, 204)
	put(2, tokenB, 409)
	put(1, tokenA, 409)
	f.checkDB(t, "SELECT version=2 AND approved_version IS NULL AND expires_at=$1 FROM call_activities", expires.Add(30*time.Second))
	if len(f.apns.updates) != 0 {
		t.Fatal("sent push while waiting for admission")
	}
	state.Store(&admission{Status: "approved", Expires: expires})
	f.revoked.Store(true)
	change()
	if len(f.apns.updates) != 0 {
		t.Fatal("approved revoked session")
	}
	f.revoked.Store(false)
	change()
	change()
	put(3, tokenA, 204)
	f.checkDB(t, "SELECT version=3 AND approved_version=3 FROM call_activities")
	put(4, tokenB, 204)
	f.checkDB(t, "SELECT version=4 AND approved_version=4 FROM call_activities")
	state.Store(nil)
	change()
	change()
	want := []admissionPush{
		{tokenA, expires.Unix(), true},  // Alert only on first approval.
		{tokenB, expires.Unix(), false}, // Rebind without a second alert.
		{tokenB, 0, false},
	}
	if !slices.Equal(f.apns.updates, want) {
		t.Fatalf("expected approval, rotation and end, got %d updates", len(f.apns.updates))
	}
	f.checkDB(t, "SELECT NOT EXISTS(SELECT FROM call_activities) AND NOT EXISTS(SELECT FROM push_jobs)")
}

func TestActivityBindingCannotBeReassigned(t *testing.T) {
	f := postgres(t)
	path := activityPath + uuid.NewString()
	data := registration()
	f.on(t, verifyActivityPath, func(map[string]any) any { return admission{Status: "waiting", Expires: time.Now().Add(time.Minute)} })
	f.request(t, "PUT", path, "ios", data, 204)
	f.request(t, "PUT", activityPath+uuid.NewString(), "ios", data, 409)
	other := registration()
	f.request(t, "PUT", activityPath+uuid.NewString(), "ios", other, 409) // same token
	data["token"], data["version"] = tokenB, 3
	f.request(t, "PUT", activityPath+uuid.NewString(), "ios", data, 409) // same seat
	sid := f.session
	f.session = uuid.New()
	f.request(t, "PUT", path, "ios", data, 409)
	f.request(t, "DELETE", path, "ios", nil, 204)
	f.checkDB(t, "SELECT version=2 AND session_id=$1 FROM call_activities", sid)
	f.session = sid
	f.request(t, "DELETE", path, "ios", nil, 204)
	f.request(t, "DELETE", path, "ios", nil, 204)
	f.checkDB(t, "SELECT NOT EXISTS(SELECT FROM call_activities)")
}

func TestActivityApprovalDuringRegistrationAndInvalidToken(t *testing.T) {
	f := postgres(t)
	var n atomic.Int32
	f.on(t, verifyActivityPath, func(map[string]any) any {
		status := "waiting"
		if n.Add(1) > 1 {
			status = "approved"
		}
		return admission{Status: status, Expires: time.Now().Add(time.Minute)}
	})
	f.apns.result = push.Outcome{Error: "unregistered", Invalid: true}
	f.request(t, "PUT", activityPath+uuid.NewString(), "ios", registration(), 204)
	if n.Load() != 2 || len(f.apns.updates) != 1 || f.apns.updates[0].until == 0 {
		t.Fatal("approval raced binding commit and was lost")
	}
	f.checkDB(t, "SELECT NOT EXISTS(SELECT FROM call_activities)")
}

func TestExpiredActivityDoesNotNotify(t *testing.T) {
	f := postgres(t)
	f.on(t, verifyActivityPath, func(map[string]any) any { return admission{Status: "waiting", Expires: time.Now().Add(time.Minute)} })
	data := registration()
	f.request(t, "PUT", activityPath+uuid.NewString(), "ios", data, 204)
	f.exec(t, "UPDATE call_activities SET expires_at=now()-interval '1 minute'")
	before := f.checks.Load()
	f.request(t, "POST", changedPath, callsKey, map[string]any{"seats": []any{data["seat_id"]}}, 204)
	if f.checks.Load() != before || len(f.apns.updates) != 0 {
		t.Fatal("processed a stale activity")
	}
}
