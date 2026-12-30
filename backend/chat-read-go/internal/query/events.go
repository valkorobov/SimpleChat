package query

import (
	"context"
	"strconv"

	"github.com/jackc/pgx/v5"
)

type chatEvent struct {
	Seq    int64  `json:"seq,string"`
	Kind   string `json:"kind"`
	Entity string `json:"entity_id"`
}

func eventMessages(events []chatEvent, after, last int64, limit int) ([]string, error) {
	// A short page before the known end is a gap, even if its prefix is contiguous.
	if int64(len(events)) != min(int64(limit), last-after) {
		return nil, Fail(410, "cursor_expired")
	}
	seen := make(map[string]bool)
	var ids []string
	for i, e := range events {
		if e.Seq != after+int64(i)+1 {
			return nil, Fail(410, "cursor_expired")
		}
		// Pass unknown kinds through as events, without interpreting their IDs.
		switch e.Kind {
		case "message.created", "message.edited", "message.deleted", "reaction.changed":
			if !seen[e.Entity] {
				ids = append(ids, e.Entity)
				seen[e.Entity] = true
			}
		}
	}
	return ids, nil
}

func Events(ctx context.Context, tx pgx.Tx, actor, chat string, after int64, limit int) (any, error) {
	access, err := authorizeRead(ctx, tx, actor, chat, true)
	if err != nil {
		return nil, err
	}
	if after < access.floor || after > access.last {
		return nil, Fail(410, "cursor_expired")
	}

	rows, err := tx.Query(ctx, `
        SELECT seq, kind, entity_id::text FROM chat_events
        WHERE chat_id = $1 AND seq > $2 ORDER BY seq LIMIT $3
    `, chat, after, limit)
	if err != nil {
		return nil, err
	}
	events, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (chatEvent, error) {
		var e chatEvent
		err := row.Scan(&e.Seq, &e.Kind, &e.Entity)
		return e, err
	})
	if err != nil {
		return nil, err
	}
	ids, err := eventMessages(events, after, access.last, limit)
	if err != nil {
		return nil, err
	}
	page, err := messagesByID(ctx, tx, chat, ids)
	if err != nil {
		return nil, err
	}
	// Each referenced message occurs once in the order of its first event.
	// Always use the current snapshot, including edits beyond this page.
	if len(page) != len(ids) {
		return nil, Fail(410, "cursor_expired")
	}
	byID := make(map[string]int, len(page))
	for i := range page {
		byID[page[i].id] = i
	}
	views, err := messageViews(ctx, tx, actor, chat, access, page)
	if err != nil {
		return nil, err
	}
	ordered := make([]messageView, len(ids))
	for i, id := range ids {
		index, found := byID[id]
		if !found {
			return nil, Fail(410, "cursor_expired")
		}
		ordered[i] = views[index]
	}

	next := after + int64(len(events))
	return Record{
		"membership_id": access.membership, "events": events, "messages": ordered,
		"next_after": strconv.FormatInt(next, 10), "last_event_seq": strconv.FormatInt(access.last, 10),
		"has_more": next < access.last,
	}, nil
}
