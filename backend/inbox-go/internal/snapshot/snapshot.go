// Package snapshot verifies private Chat responses before publishing an Inbox list.
package snapshot

import (
	"bytes"
	"cmp"
	"encoding/json"
	"errors"
	"maps"
	"slices"

	"github.com/google/uuid"
)

type Count struct {
	ChatID              uuid.UUID
	Event, Read, Unread int64
}

func (c Count) sameVersion(other Count) bool {
	return c.ChatID == other.ChatID && c.Event == other.Event && c.Read == other.Read
}

type Counts map[uuid.UUID]Count

// A request pins the exact previews offered to Chat. A concurrent read may
// evict or update the process cache before this request's response arrives.
type Request struct {
	account uuid.UUID
	known   Counts
	v2      bool
	cache   *Cache
	offered map[uuid.UUID]*preview
}

func Prepare(account uuid.UUID, known Counts, v2 bool, cache *Cache) *Request {
	r := &Request{account: account, known: maps.Clone(known), v2: v2}
	if v2 && cache != nil {
		r.cache = cache
		r.offered = cache.capture(account, r.known)
	}
	return r
}

func (r *Request) Body() ([]byte, error) {
	body := struct {
		Account  uuid.UUID            `json:"account_id"`
		Known    map[uuid.UUID][3]any `json:"known"`
		Previews *[]uuid.UUID         `json:"previews,omitempty"`
	}{Account: r.account, Known: make(map[uuid.UUID][3]any, len(r.known))}
	for mid, c := range r.known {
		body.Known[mid] = [3]any{c.ChatID, c.Event, c.Read}
	}
	if r.v2 {
		mids := make([]uuid.UUID, 0, len(r.offered))
		for mid := range r.offered {
			mids = append(mids, mid)
		}
		body.Previews = &mids
	}
	return json.Marshal(body)
}

type Page struct {
	Counts                 Counts
	CountHits, PreviewHits int
	items                  []*card
	avatar                 *uuid.UUID
}

var invalid = errors.New("invalid Chat snapshot")

func (r *Request) Resolve(raw []byte) (*Page, error) {
	if r.v2 {
		return resolve[compact](r, raw)
	}
	return resolve[row](r, raw)
}

func resolve[T row | compact](r *Request, raw []byte) (*Page, error) {
	var wire struct {
		Account uuid.UUID           `json:"account_id"`
		Version int                 `json:"version"`
		Total   *int                `json:"total"`
		Items   []T                 `json:"items"`
		Avatar  nullable[uuid.UUID] `json:"own_avatar_id"`
		Reuse   []uuid.UUID         `json:"reuse"`
	}
	if json.Unmarshal(raw, &wire) != nil || wire.Account == uuid.Nil || wire.Account != r.account ||
		wire.Items == nil || wire.Total == nil || *wire.Total != len(wire.Items) || !wire.Avatar.set {
		return nil, invalid
	}
	// v1 signals reuse by returning an ID list and a zero placeholder.
	// In v2 the count itself is null. A matching version must be reused.
	reuse := make(map[uuid.UUID]bool, len(wire.Reuse))
	if r.v2 {
		if wire.Version != 2 || wire.Reuse != nil {
			return nil, invalid
		}
	} else {
		if wire.Version != 0 || wire.Reuse == nil {
			return nil, invalid
		}
		for _, mid := range wire.Reuse {
			if reuse[mid] {
				return nil, invalid
			}
			reuse[mid] = true
		}
	}
	n := len(wire.Items)
	// Allocate the cards together and sort references, keeping the large
	// card values in place when sorting accounts with many memberships.
	cards := make([]card, n)
	page := &Page{Counts: make(Counts, n), items: make([]*card, n), avatar: wire.Avatar.value}
	seen := make(map[uuid.UUID]bool, n)
	var fresh []*card
	for i, data := range wire.Items {
		item := row(data)
		mid := item.Membership
		if _, ok := page.Counts[mid]; ok || seen[item.Chat] || !item.complete() {
			return nil, invalid
		}
		seen[item.Chat] = true
		count := Count{ChatID: item.Chat, Event: *item.Event, Read: *item.Read}
		cached, found := r.known[mid]
		hit := found && cached.sameVersion(count)
		if r.v2 {
			if hit != (item.Unread == nil) {
				return nil, invalid
			}
		} else if item.Unread == nil || hit != reuse[mid] || (hit && *item.Unread != 0) {
			return nil, invalid
		}
		if hit {
			page.CountHits++
			count.Unread = cached.Unread
		} else {
			count.Unread = *item.Unread
		}
		if count.Read < 0 || count.Event < count.Read || count.Unread < 0 || count.Unread > count.Event-count.Read {
			return nil, invalid
		}
		eligible := item.Saved || item.Peer.value != nil
		if r.v2 {
			offer := r.offered[mid]
			if item.reuseMessage != (eligible && hit && offer != nil) {
				return nil, invalid
			}
			if item.reuseMessage {
				item.Message.value = offer.message
				page.PreviewHits++
			}
		}
		cards[i] = item.card(count)
		c := &cards[i]
		if !c.valid(r.account, r.v2) {
			return nil, invalid
		}
		page.Counts[mid] = count
		page.items[i] = c
		if r.cache != nil && eligible && !item.reuseMessage {
			fresh = append(fresh, c)
		}
	}
	if !r.v2 && page.CountHits != len(reuse) {
		return nil, invalid
	}
	// Reject the entire snapshot on any bad row, including at the tail.
	if r.cache != nil {
		r.cache.update(r.account, r.known, page.Counts, fresh)
	}
	slices.SortFunc(page.items, func(a, b *card) int {
		switch {
		case a.Pinned != nil && b.Pinned == nil:
			return -1
		case a.Pinned == nil && b.Pinned != nil:
			return 1
		}
		return cmp.Or(b.stamp().Compare(a.stamp()), bytes.Compare(b.Chat[:], a.Chat[:]))
	})
	return page, nil
}
