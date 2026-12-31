package snapshot

import (
	"fmt"
	"sync"
	"testing"
	"time"
)

func reuse() []any {
	r := v2()
	r[3], r[4] = nil, "reuse"
	return r
}

func TestPreviewConfirmationAndConcurrentUpdate(t *testing.T) {
	cache := NewCache()
	first := mustRead(t, Prepare(accountID, nil, true, cache), response(t, 2, v2()))
	pending := Prepare(accountID, first.Counts, true, cache)
	body, err := pending.Body()
	if err != nil {
		t.Fatal(err)
	}
	equalJSON(t, body, fmt.Sprintf(`{"account_id":"%s","known":{"%s":["%s",5,1]},"previews":["%s"]}`, accountID, memberID, chatID, memberID))
	for _, req := range []*Request{
		Prepare(id(40), first.Counts, true, cache),
		Prepare(accountID, first.Counts, true, nil),
		Prepare(accountID, first.Counts, true, NewCache()),
		Prepare(accountID, first.Counts, false, cache),
	} {
		if len(req.offered) > 0 {
			t.Fatal("ineligible offer")
		}
	}
	compact := v2()
	compact[3] = nil
	if _, err := pending.Resolve(response(t, 2, compact)); err == nil {
		t.Fatal("accepted fresh preview instead of confirmation")
	}
	cold := Prepare(accountID, first.Counts, true, nil)
	if _, err := cold.Resolve(response(t, 2, reuse())); err == nil {
		t.Fatal("accepted reuse without a local offer")
	}
	if p := mustRead(t, cold, response(t, 2, compact)); p.CountHits != 1 || p.PreviewHits != 0 {
		t.Fatal("count and preview hits must be independent")
	}

	// A newer delete wins in the LRU, but the in-flight response must use
	// exactly what it offered and take all permission data from Chat.
	deleted := v2()
	deleted[0].([]any)[4] = 6
	deleted[4].(object)["deleted_at"] = posted
	deleted[4].(object)["text"] = ""
	current := mustRead(t, pending, response(t, 2, deleted))
	cache.Discard(accountID, first.Counts)
	mustRead(t, Prepare(accountID, nil, true, cache), response(t, 2, v2()))
	if len(Prepare(accountID, first.Counts, true, cache).offered) > 0 {
		t.Fatal("stale response superseded newer version")
	}
	edited := reuse()
	edited[1].(object)["display_name"] = "Лиса"
	edited[0].([]any)[15] = false
	edited[2] = nil
	hit := mustRead(t, pending, response(t, 2, edited))
	c := hit.items[0]
	if hit.PreviewHits != 1 || c.Title != "Лиса" || c.Blocked || c.Avatar != nil || *c.Message.Text != "Привет" {
		t.Fatal("incorrect reconstruction of in-flight response")
	}
	hit = mustRead(t, Prepare(accountID, current.Counts, true, cache), response(t, 2, reuseWithEvent(6)))
	if hit.PreviewHits != 1 || hit.items[0].Message.Deleted == nil {
		t.Fatal("lost tombstone")
	}
	mustRead(t, Prepare(accountID, current.Counts, true, cache), response(t, 2))
	if len(cache.rows) != 0 || cache.bytes != 0 {
		t.Fatal("departed membership was retained")
	}
}

func reuseWithEvent(event int64) []any {
	r := reuse()
	r[0].([]any)[4] = event
	return r
}

func TestPreviewLimits(t *testing.T) {
	cache := NewCache()
	now := time.Now()
	cache.now = func() time.Time { return now }
	cache.capacity = 2
	add := func(n int) Counts {
		row := v2()
		row[0].([]any)[0], row[0].([]any)[1] = id(n), id(n+1)
		return mustRead(t, Prepare(accountID, nil, true, cache), response(t, 2, row)).Counts
	}
	has := func(counts Counts) bool { return len(Prepare(accountID, counts, true, cache).offered) == 1 }
	first := add(100)
	size := cache.bytes
	second := add(102)
	if !has(first) {
		t.Fatal("missed first")
	}
	third := add(104)
	if has(second) || !has(first) || !has(third) || cache.bytes != 2*size {
		t.Fatal("wrong LRU eviction")
	}
	now = now.Add(119 * time.Second)
	add(100)
	if !has(first) {
		t.Fatal("premature eviction")
	}
	now = now.Add(time.Second)
	if has(first) {
		t.Fatal("read renewed expiry")
	}
	cache.Prune()
	if len(cache.rows) != 0 || cache.bytes != 0 {
		t.Fatal("expired rows retained")
	}
	cache.maxBytes = size
	add(100)
	add(102)
	if !has(second) || has(first) {
		t.Fatal("wrong byte-limit eviction")
	}
	cache.Discard(accountID, second)
	cache.maxBytes--
	if has(add(100)) || cache.bytes != 0 {
		t.Fatal("accepted oversized entry")
	}
}

func TestCacheSharedAcrossHandlers(t *testing.T) {
	cache := NewCache()
	req := Prepare(accountID, nil, true, cache)
	raw := response(t, 2, v2())
	hit := response(t, 2, reuse())
	miss := v2()
	miss[3] = nil
	full := response(t, 2, miss)
	known := mustRead(t, req, raw).Counts
	var wg sync.WaitGroup
	for i := range 12 {
		wg.Go(func() {
			for range 15 {
				r := Prepare(accountID, known, true, cache)
				data := full
				if r.offered[memberID] != nil {
					data = hit
				}
				if _, err := r.Resolve(data); err != nil {
					t.Error(err)
				}
				if i%2 == 0 {
					cache.Discard(accountID, known)
				}
				cache.Prune()
			}
		})
	}
	wg.Wait()
}
