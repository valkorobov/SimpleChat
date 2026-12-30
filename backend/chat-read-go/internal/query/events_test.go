package query

import (
	"errors"
	"math"
	"slices"
	"testing"
)

func TestEventMessagesFirstReferenceOrder(t *testing.T) {
	events := []chatEvent{
		{8, "membership.changed", "user"},
		{9, "reaction.changed", "b"},
		{10, "future.kind", "other"},
		{11, "message.created", "a"},
		{12, "message.edited", "b"},
		{13, "message.deleted", "c"},
	}
	ids, err := eventMessages(events, 7, 100, len(events))
	if err != nil || !slices.Equal(ids, []string{"b", "a", "c"}) {
		t.Fatalf("ids=%v, err=%v", ids, err)
	}
}

func TestEventMessagesRejectGaps(t *testing.T) {
	for _, events := range [][]chatEvent{
		nil, {{Seq: 5}}, {{Seq: 5}, {Seq: 7}}, {{Seq: 6}, {Seq: 7}}, {{Seq: 5}, {Seq: 5}},
	} {
		_, err := eventMessages(events, 4, 6, 100)
		var failure *Error
		if !errors.As(err, &failure) || failure.Status != 410 || failure.Code != "cursor_expired" {
			t.Errorf("events=%v, err=%v", events, err)
		}
	}
	if ids, err := eventMessages(nil, math.MaxInt64, math.MaxInt64, 100); err != nil || len(ids) != 0 {
		t.Errorf("empty last page: ids=%v, err=%v", ids, err)
	}
}
