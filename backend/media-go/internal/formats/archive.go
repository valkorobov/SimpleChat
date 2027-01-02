package formats

import (
	"bytes"
	"encoding/binary"
	"io"
)

// Read just the central directory, never member data. archive/zip.NewReader
// would allocate a File for every header before validating the claimed count.
func checkArchive(f io.ReaderAt, size int64) error {
	const (
		endSize      = 22
		endMarker    = "PK\x05\x06"
		entryMarker  = "PK\x01\x02"
		maxEntries   = 4096
		maxDirectory = 4 * mib
	)
	if size < endSize {
		return nil
	}
	var head [4]byte
	if _, err := f.ReadAt(head[:], 0); err != nil {
		return err
	}
	if string(head[:]) != "PK\x03\x04" && string(head[:]) != endMarker {
		return nil
	}
	tail := make([]byte, min(size, endSize+65535))
	if _, err := f.ReadAt(tail, size-int64(len(tail))); err != nil {
		return err
	}
	end := bytes.LastIndex(tail[:len(tail)-endSize+4], []byte(endMarker))
	if end < 0 {
		return nil
	}

	le := binary.LittleEndian
	length := int64(le.Uint32(tail[end+12:]))
	if le.Uint16(tail[end+10:]) > maxEntries || length > maxDirectory {
		return Rejected("archive_limits")
	}
	stop := size - int64(len(tail)-end)
	start := stop - length
	if start < 0 {
		return nil
	}
	// Some writers use offsets relative to the beginning of a ZIP payload.
	// Also check for a real header at an earlier declared offset so a short
	// directory length cannot hide entries from the limits below.
	if offset := int64(le.Uint32(tail[end+16:])); offset < start {
		if _, err := f.ReadAt(head[:], offset); err != nil {
			return err
		}
		if string(head[:]) == entryMarker {
			start = offset
		}
	}
	if stop-start > maxDirectory {
		return Rejected("archive_limits")
	}

	var header [46]byte
	remaining := uint64(150 * mib)
	encrypted := false
	for count := 0; start+int64(len(header)) <= stop; count++ {
		if _, err := f.ReadAt(header[:], start); err != nil {
			return err
		}
		if string(header[:4]) != entryMarker {
			break
		}
		if count >= maxEntries {
			return Rejected("archive_limits")
		}
		nameLen, extraLen, commentLen := le.Uint16(header[28:]), le.Uint16(header[30:]), le.Uint16(header[32:])
		extraAt := start + int64(len(header)) + int64(nameLen)
		start = extraAt + int64(extraLen) + int64(commentLen)
		if start > stop {
			break
		}

		unpacked := uint64(le.Uint32(header[24:]))
		if unpacked == 0xffffffff {
			// The trailer buffer is always at least as large as this extra
			// field. Reuse it instead of allocating per entry.
			extra := tail[:extraLen]
			if _, err := f.ReadAt(extra, extraAt); err != nil {
				return err
			}
			unpacked = zip64Size(extra)
		}
		if unpacked > remaining {
			return Rejected("archive_limits")
		}
		remaining -= unpacked
		encrypted = encrypted || le.Uint16(header[8:])&1 != 0
	}
	if encrypted {
		return Rejected("encrypted_file")
	}
	return nil
}

// When the 32-bit size is saturated, the uncompressed size is the first
// value in the ZIP64 extra field. A missing size cannot satisfy the limit.
func zip64Size(extra []byte) uint64 {
	le := binary.LittleEndian
	for len(extra) >= 4 {
		tag, n := le.Uint16(extra), int(le.Uint16(extra[2:]))
		extra = extra[4:]
		if len(extra) < n {
			break
		}
		if tag == 1 && n >= 8 {
			return le.Uint64(extra)
		}
		extra = extra[n:]
	}
	return 0xffffffff
}
