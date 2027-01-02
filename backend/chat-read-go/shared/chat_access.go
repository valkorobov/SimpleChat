package shared

import (
	"crypto/subtle"
	"encoding/json"
	"net/http"
	"os"
	"sync/atomic"

	"simplechat/chat-read/internal/server"
)

// ChatAccessOwner and DedicatedKey use the same validation on both sides of the RPC.
func ChatAccessOwner() (string, error)         { return server.ChatAccessOwner() }
func DedicatedKey(name string) (string, error) { return server.DedicatedKey(name) }

// AccessStats is a load-test-only endpoint. Its counters have fixed names,
// never request identifiers, and require a credential separate from the RPCs.
type AccessStats struct {
	key      string
	Counters map[string]*atomic.Int64
}

func NewAccessStats(methods ...string) (*AccessStats, error) {
	if os.Getenv("SIMPLECHAT_CHAT_ACCESS_STATS") != "1" {
		return nil, nil
	}
	key, err := DedicatedKey("CHAT_ACCESS_STATS_KEY")
	if err != nil {
		return nil, err
	}
	s := &AccessStats{key: key, Counters: make(map[string]*atomic.Int64)}
	for _, method := range methods {
		for _, suffix := range []string{"", "_checks", "_retries", "_failures", "_rpc_us", "_pool_us"} {
			s.Counters[method+suffix] = new(atomic.Int64)
		}
	}
	return s, nil
}

func (s *AccessStats) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	tokens := r.Header.Values("X-Internal-Token")
	if len(tokens) != 1 || s.key == "" || subtle.ConstantTimeCompare([]byte(tokens[0]), []byte(s.key)) != 1 {
		w.WriteHeader(http.StatusForbidden)
		return
	}
	result := make(map[string]int64, len(s.Counters))
	for name, counter := range s.Counters {
		result[name] = counter.Load()
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(result)
}
