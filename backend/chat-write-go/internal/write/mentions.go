package write

import (
	"github.com/jackc/pgx/v5"
	"golang.org/x/text/cases"

	"simplechat/chat-read/shared"
)

func (o *operation) mentionedIDs() []string {
	ids := make([]string, len(o.Mentions))
	for i, m := range o.Mentions {
		ids[i] = m.AccountID
	}
	return ids
}

func (o *operation) mentionParticipants() ([]string, error) {
	if o.Op == "send" {
		if err := o.lockChats(false); err != nil {
			return nil, err
		}
		if accepted, err := o.receipt(); accepted || err != nil {
			return nil, err
		}
	} else {
		m, err := o.target()
		if err != nil {
			return nil, err
		}
		if m.sender != o.Actor {
			return nil, shared.Fail(403, "forbidden")
		}
	}
	if !o.access.group {
		return nil, shared.Fail(422, "invalid_mentions")
	}
	rows, err := o.tx.Query(o.ctx, `SELECT account_id::text FROM memberships
		WHERE chat_id=$1 AND account_id=ANY($2::text[]::uuid[])`, o.ChatID, o.mentionedIDs())
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, pgx.RowTo[string])
}

func (o *operation) checkMentions(oldText string, old []Mention) error {
	if len(o.Mentions) == 0 {
		return nil
	}
	if !o.access.group {
		return shared.Fail(422, "invalid_mentions")
	}
	rows, err := o.tx.Query(o.ctx, `SELECT p.account_id::text,p.username FROM memberships m
		JOIN chat_profiles p ON p.account_id=m.account_id
		WHERE m.chat_id=$1 AND m.account_id=ANY($2::text[]::uuid[])`, o.ChatID, o.mentionedIDs())
	if err != nil {
		return err
	}
	defer rows.Close()
	usernames := make(map[string]string)
	for rows.Next() {
		var id, name string
		if err := rows.Scan(&id, &name); err != nil {
			return err
		}
		usernames[id] = name
	}
	if err := rows.Err(); err != nil {
		return err
	}
	return validateMentions(o.Text, o.Mentions, usernames, oldText, old)
}

// A previous link may be preserved once, even if a different member now
// owns that username. Every new link must use the current membership.
func validateMentions(text string, mentions []Mention, usernames map[string]string, oldText string, old []Mention) error {
	type link struct{ label, id string }
	original := make(map[link]int, len(old))
	before := []rune(oldText)
	for _, m := range old {
		if m.Start >= 0 && m.Start < m.End && m.End <= len(before) {
			original[link{string(before[m.Start:m.End]), m.AccountID}]++
		}
	}
	fold := cases.Fold()
	after := []rune(text)
	last := 0
	for _, m := range mentions {
		if m.Start < last || m.Start >= m.End || m.End > len(after) {
			return shared.Fail(422, "invalid_mentions")
		}
		k := link{string(after[m.Start:m.End]), m.AccountID}
		if original[k] > 0 {
			original[k]--
		} else if name, ok := usernames[m.AccountID]; !ok || fold.String(k.label) != "@"+fold.String(name) {
			return shared.Fail(422, "invalid_mentions")
		}
		last = m.End
	}
	return nil
}
