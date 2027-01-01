package events

import (
	"context"
	"errors"
	"slices"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"simplechat/profile/internal/core"
)

func runReconciliation(ctx context.Context, s *core.Service, joined <-chan struct{}) {
	select {
	case <-ctx.Done():
		return
	case <-joined:
	}
	delay := time.Second
	for ctx.Err() == nil {
		if err := reconcile(ctx, s.DB, s.Page); err != nil {
			if ctx.Err() != nil {
				return
			}
			s.Monitor.Failure(ctx, "profile.reconcile")
			if pause(ctx, delay) != nil {
				return
			}
			delay = min(2*delay, time.Minute)
			continue
		}
		s.Monitor.ProfileReconciled(ctx)
		delay = time.Second
		select {
		case <-ctx.Done():
			return
		case <-time.After(15 * time.Minute):
		}
	}
}

type exportPage func(context.Context, *uuid.UUID) ([]core.Entry, error)

// The first pass is resumable from the beginning. The second pass also
// compares the terminal empty page, catching unexpected extra local rows.
func reconcile(ctx context.Context, db *pgxpool.Pool, page exportPage) error {
	var after *uuid.UUID
	for {
		rows, err := page(ctx, after)
		if err != nil {
			return err
		}
		if len(rows) == 0 {
			break
		}
		if err := merge(ctx, db, rows); err != nil {
			return err
		}
		after = &rows[len(rows)-1].AccountID
	}
	after = nil
	for {
		want, err := page(ctx, after)
		if err != nil {
			return err
		}
		got, err := localPage(ctx, db, after)
		if err != nil {
			return err
		}
		if !slices.Equal(got, want) {
			return errors.New("public profile directories diverged")
		}
		if len(want) == 0 {
			return nil
		}
		after = &want[len(want)-1].AccountID
	}
}

func localPage(ctx context.Context, db *pgxpool.Pool, after *uuid.UUID) ([]core.Entry, error) {
	rows, err := db.Query(ctx, `
		SELECT account_id, username, display_name, profile_version
		FROM public_profiles WHERE $1::uuid IS NULL OR account_id > $1
		ORDER BY account_id LIMIT $2`, after, core.PageSize)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, pgx.RowToStructByPos[core.Entry])
}
