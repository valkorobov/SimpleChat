package snapshot

import (
	"container/list"
	"encoding/json"
	"sync"
	"time"

	"github.com/google/uuid"
)

type cacheKey struct {
	account, membership uuid.UUID
}

// Entries are immutable, including a confirmed absence of a last message.
// Each in-flight request holds its own references, independent of eviction.
type preview struct {
	key     cacheKey
	version Count
	message *message
	expires time.Time
	size    int
}

// Cache stores snippets of direct and saved chats, never permissions, group
// authors or membership metadata. A hit always requires Chat confirmation.
type Cache struct {
	mu                 sync.Mutex
	rows               map[cacheKey]*list.Element
	lru                list.List
	bytes              int
	capacity, maxBytes int
	now                func() time.Time
}

func NewCache() *Cache {
	return &Cache{
		rows:     make(map[cacheKey]*list.Element),
		capacity: 4096, maxBytes: 4 << 20, now: time.Now,
	}
}

func (c *Cache) remove(element *list.Element) {
	old := c.lru.Remove(element).(*preview)
	delete(c.rows, old.key)
	c.bytes -= old.size
}

func (c *Cache) Prune() {
	c.mu.Lock()
	defer c.mu.Unlock()
	now := c.now()
	for _, e := range c.rows {
		if !e.Value.(*preview).expires.After(now) {
			c.remove(e)
		}
	}
}

func (c *Cache) capture(account uuid.UUID, known Counts) map[uuid.UUID]*preview {
	c.mu.Lock()
	defer c.mu.Unlock()
	now := c.now()
	out := make(map[uuid.UUID]*preview)
	for mid, count := range known {
		e := c.rows[cacheKey{account, mid}]
		if e == nil {
			continue
		}
		entry := e.Value.(*preview)
		if !entry.expires.After(now) {
			c.remove(e)
		} else if entry.version.sameVersion(count) {
			c.lru.MoveToBack(e)
			out[mid] = entry
		}
	}
	return out
}

func (c *Cache) Discard(account uuid.UUID, previous Counts) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.discardMissing(account, previous, nil)
}

func (c *Cache) discardMissing(account uuid.UUID, previous, current Counts) {
	for mid, count := range previous {
		if _, ok := current[mid]; ok {
			continue
		}
		e := c.rows[cacheKey{account, mid}]
		if e != nil && e.Value.(*preview).version.sameVersion(count) {
			c.remove(e)
		}
	}
}

func (c *Cache) update(account uuid.UUID, previous, current Counts, fresh []*card) {
	// Account only for newly transmitted snippets, outside the cache lock.
	pending := make([]*preview, 0, len(fresh))
	for _, item := range fresh {
		raw, err := json.Marshal(item.Message)
		if err != nil {
			continue
		}
		pending = append(pending, &preview{
			key: cacheKey{account, item.Membership}, version: current[item.Membership],
			message: item.Message, size: len(raw),
		})
	}

	c.mu.Lock()
	defer c.mu.Unlock()
	c.discardMissing(account, previous, current)
	expires := c.now().Add(120 * time.Second)
	for _, entry := range pending {
		if e := c.rows[entry.key]; e != nil {
			prev, next := e.Value.(*preview).version, entry.version
			// A late response cannot overwrite a newer edit, advance a
			// different membership or refresh the lifetime of an exact hit.
			if prev.ChatID != next.ChatID || prev.Event > next.Event || prev.Read > next.Read || prev.sameVersion(next) {
				continue
			}
			c.remove(e)
		}
		if entry.size > c.maxBytes {
			continue
		}
		entry.expires = expires
		c.rows[entry.key] = c.lru.PushBack(entry)
		c.bytes += entry.size
		for c.lru.Len() > c.capacity || c.bytes > c.maxBytes {
			c.remove(c.lru.Front())
		}
	}
}
