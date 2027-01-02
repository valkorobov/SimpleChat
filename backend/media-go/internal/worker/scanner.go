package worker

import (
	"bufio"
	"context"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"os"
	"strings"
	"time"

	"simplechat/media/internal/formats"
)

func scan(ctx context.Context, addr, path string) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	c, err := (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "tcp", addr)
	if err != nil {
		return err
	}
	defer c.Close()
	stop := context.AfterFunc(ctx, func() { c.Close() })
	defer stop()
	if err = c.SetDeadline(time.Now().Add(130 * time.Second)); err != nil {
		return err
	}
	if _, err = io.WriteString(c, "zINSTREAM\x00"); err != nil {
		return err
	}
	buf := make([]byte, 4+65536)
	for {
		n, err := f.Read(buf[4:])
		if err != nil && !errors.Is(err, io.EOF) {
			return err
		}
		binary.BigEndian.PutUint32(buf[:4], uint32(n))
		if _, err = c.Write(buf[:4+n]); err != nil {
			return err
		}
		if n == 0 {
			break
		}
	}
	reader := bufio.NewReaderSize(c, 4096)
	reply, err := reader.ReadSlice(0)
	if err != nil {
		return err
	}
	if reader.Buffered() != 0 {
		return errors.New("unexpected ClamAV response suffix")
	}
	if string(reply) == "stream: OK\x00" {
		return nil
	}
	if strings.HasSuffix(string(reply), " FOUND\x00") {
		return formats.Rejected("unsafe_content")
	}
	return errors.New("unknown ClamAV response")
}
