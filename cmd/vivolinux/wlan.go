package main

import (
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/netip"
	"strings"
	"sync"
	"syscall"
	"time"

	"vivolinux/internal/vivo"
)

const (
	pcsuiteService    = "com.vivo.pcsuite.SERVICE"
	pcsuitePayloadID  = 87654321
	ssdpMulticast     = "239.255.255.250:2200"
	wlanAcceptTimeout = 45 * time.Second
)

var wlanPort = "10191"

var errAccountPhoneMissing = errors.New("no same-account phone found on this network; unlock the phone and keep Office Kit open")
var errAccountPhoneRefused = errors.New("phone refused the vivo account connection")
var errAccountPhoneBusy = errors.New("phone is busy with another connection")

type wlanPayload struct {
	ID         int64  `json:"id"`
	Type       int    `json:"type"`
	ServiceID  string `json:"service_id"`
	TargetID   string `json:"target_id"`
	DeviceName string `json:"deviceName,omitempty"`
	OpenID     string `json:"open_Id,omitempty"`
	Bytes      []int  `json:"bytes,omitempty"`
	ExtraInfo  string `json:"extra_info,omitempty"`
	Account    string `json:"account,omitempty"`
}

type wlanLink struct {
	conn  net.Conn
	phone netip.Addr
}

func (l *wlanLink) close() {
	if l != nil && l.conn != nil {
		l.conn.Close()
	}
}

func encodeWLAN(payload wlanPayload) ([]byte, error) {
	body, err := json.Marshal(payload)
	if err != nil || len(body) < 1 || len(body) > 1024*1024 {
		return nil, errors.New("invalid account connection message")
	}
	frame := append([]byte("PAY_LOAD_1"), make([]byte, 4)...)
	binary.BigEndian.PutUint32(frame[10:], uint32(len(body)))
	return append(frame, body...), nil
}

func readWLAN(r io.Reader) (wlanPayload, error) {
	header := make([]byte, 14)
	if _, err := io.ReadFull(r, header); err != nil {
		return wlanPayload{}, err
	}
	if string(header[:10]) != "PAY_LOAD_1" {
		return wlanPayload{}, errors.New("invalid account connection frame")
	}
	size := int(binary.BigEndian.Uint32(header[10:]))
	if size < 1 || size > 1024*1024 {
		return wlanPayload{}, errors.New("invalid account connection frame length")
	}
	body := make([]byte, size)
	if _, err := io.ReadFull(r, body); err != nil {
		return wlanPayload{}, err
	}
	var payload wlanPayload
	if json.Unmarshal(body, &payload) != nil || payload.ID != pcsuitePayloadID {
		return wlanPayload{}, errors.New("invalid account connection reply")
	}
	return payload, nil
}

func wlanConnectRequest(account vivoAccount, session *vivo.Session) wlanPayload {
	extra, _ := json.Marshal(map[string]any{"isAutoConnectNew": "1", "pcPcsuiteVersion": 722, "connectType": 0, "token": session.Token})
	return wlanPayload{
		ID: pcsuitePayloadID, Type: 1, ServiceID: pcsuiteService, TargetID: session.Identity.DeviceID,
		DeviceName: session.HostName, OpenID: account.OpenID, Bytes: []int{0}, ExtraInfo: string(extra),
	}
}

func handshakeAccountPhone(ctx context.Context, address netip.Addr, account vivoAccount, session *vivo.Session) (*wlanLink, error) {
	dialer := net.Dialer{Timeout: 3 * time.Second}
	conn, err := dialer.DialContext(ctx, "tcp", net.JoinHostPort(address.String(), wlanPort))
	if err != nil {
		return nil, err
	}
	fail := func(err error) (*wlanLink, error) {
		conn.Close()
		return nil, err
	}
	frame, err := encodeWLAN(wlanConnectRequest(account, session))
	if err != nil {
		return fail(err)
	}
	deadline, ok := ctx.Deadline()
	if !ok {
		deadline = time.Now().Add(wlanAcceptTimeout)
	}
	if err = conn.SetDeadline(deadline); err != nil {
		return fail(err)
	}
	if _, err = conn.Write(frame); err != nil {
		return fail(err)
	}
	reply, err := readWLAN(conn)
	if err != nil {
		return fail(err)
	}
	if reply.OpenID != account.OpenID {
		return fail(errLoginRequired)
	}
	if len(reply.Bytes) == 0 {
		return fail(errAccountPhoneRefused)
	}
	switch reply.Bytes[0] {
	case 1:
		conn.SetDeadline(time.Time{})
		return &wlanLink{conn: conn, phone: address}, nil
	case 2:
		return fail(errAccountPhoneRefused)
	default:
		return fail(errAccountPhoneBusy)
	}
}

func parseSSDPPhone(data []byte, from netip.Addr, openID string) (netip.Addr, bool) {
	text := strings.TrimSpace(string(data))
	if !strings.HasPrefix(text, "RESPONSE * HTTP/1.1") || !from.IsPrivate() {
		return netip.Addr{}, false
	}
	payload := text
	if i := strings.Index(text, "compatGsonStr:"); i >= 0 {
		raw := strings.TrimSpace(strings.SplitN(text[i+len("compatGsonStr:"):], "\r\n", 2)[0])
		decoded, err := base64.StdEncoding.DecodeString(raw)
		if err != nil {
			return netip.Addr{}, false
		}
		payload = string(decoded)
	}
	var info struct {
		OpenID string `json:"openId"`
	}
	if json.Unmarshal([]byte(payload), &info) != nil {
		return netip.Addr{}, false
	}
	if info.OpenID != "" && info.OpenID != openID {
		return netip.Addr{}, false
	}
	return from, true
}

func searchAccountPhones(ctx context.Context, localIP, openID, deviceID string) []netip.Addr {
	local, err := netip.ParseAddr(localIP)
	if err != nil || !local.IsPrivate() {
		return nil
	}
	conn, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.ParseIP(localIP), Port: 0})
	if err != nil {
		return nil
	}
	defer conn.Close()
	if raw, err := conn.SyscallConn(); err == nil {
		raw.Control(func(fd uintptr) { syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, syscall.SO_BROADCAST, 1) })
	}
	message := []byte("M-SEARCH * HTTP/1.1\r\nHost:239.255.255.250:2200\r\nMan:\"ssdp:discover\"\r\nMX:5\r\nST:vivo_connect\r\ndeviceId:" + deviceID + "\r\nopenId:" + openID + "\r\nService:" + pcsuiteService + "\r\n\r\n")
	deadline := time.Now().Add(2 * time.Second)
	if until, ok := ctx.Deadline(); ok && until.Before(deadline) {
		deadline = until
	}
	conn.SetDeadline(deadline)
	for _, dest := range []string{ssdpMulticast, "255.255.255.255:2200"} {
		addr, err := net.ResolveUDPAddr("udp4", dest)
		if err == nil {
			conn.WriteToUDP(message, addr)
		}
	}
	seen := map[netip.Addr]bool{}
	var found []netip.Addr
	buf := make([]byte, 8192)
	for {
		n, src, err := conn.ReadFromUDP(buf)
		if err != nil {
			break
		}
		from, ok := netip.AddrFromSlice(src.IP)
		if !ok {
			continue
		}
		from = from.Unmap()
		if phone, ok := parseSSDPPhone(buf[:n], from, openID); ok && !seen[phone] {
			seen[phone] = true
			found = append(found, phone)
		}
	}
	return found
}

func lanPrefix(localIP string) (netip.Prefix, bool) {
	local, err := netip.ParseAddr(localIP)
	if err != nil {
		return netip.Prefix{}, false
	}
	interfaces, err := net.Interfaces()
	if err != nil {
		return netip.Prefix{}, false
	}
	for _, iface := range interfaces {
		addresses, _ := iface.Addrs()
		for _, value := range addresses {
			prefix, err := netip.ParsePrefix(value.String())
			if err == nil && prefix.Addr() == local && prefix.Addr().Is4() {
				return prefix.Masked(), true
			}
		}
	}
	return netip.PrefixFrom(local, 24).Masked(), local.Is4()
}

func scanAccountPhones(ctx context.Context, localIP string) []netip.Addr {
	prefix, ok := lanPrefix(localIP)
	if !ok || prefix.Bits() < 24 {
		return nil
	}
	local, _ := netip.ParseAddr(localIP)
	var (
		mu    sync.Mutex
		found []netip.Addr
		wg    sync.WaitGroup
		sem   = make(chan struct{}, 32)
	)
	for addr := prefix.Addr(); prefix.Contains(addr); addr = addr.Next() {
		if addr == local || addr.As4()[3] == 0 || addr.As4()[3] == 255 {
			continue
		}
		if ctx.Err() != nil {
			break
		}
		candidate := addr
		wg.Add(1)
		sem <- struct{}{}
		go func() {
			defer wg.Done()
			defer func() { <-sem }()
			dialer := net.Dialer{Timeout: time.Second}
			conn, err := dialer.DialContext(ctx, "tcp", net.JoinHostPort(candidate.String(), wlanPort))
			if err != nil {
				return
			}
			conn.Close()
			mu.Lock()
			found = append(found, candidate)
			mu.Unlock()
		}()
	}
	wg.Wait()
	return found
}

func uniquePrivate(addresses []netip.Addr) []netip.Addr {
	seen := map[netip.Addr]bool{}
	var out []netip.Addr
	for _, address := range addresses {
		address = address.Unmap()
		if !address.IsValid() || !address.IsPrivate() || seen[address] {
			continue
		}
		seen[address] = true
		out = append(out, address)
	}
	return out
}

func waitPhoneSession(ctx context.Context, address netip.Addr) error {
	ready, stop := context.WithTimeout(ctx, 8*time.Second)
	defer stop()
	for {
		probe, err := (&net.Dialer{Timeout: 400 * time.Millisecond}).DialContext(ready, "tcp", net.JoinHostPort(address.String(), "10380"))
		if err == nil {
			probe.Close()
			return nil
		}
		if ready.Err() != nil {
			return errors.New("phone accepted the account connection but did not open the session port")
		}
		time.Sleep(200 * time.Millisecond)
	}
}

func connectAccountLAN(ctx context.Context, account vivoAccount, session *vivo.Session, localIP string, hint netip.Addr) (*wlanLink, error) {
	ctx, cancel := context.WithTimeout(ctx, wlanAcceptTimeout)
	defer cancel()
	candidates := uniquePrivate([]netip.Addr{hint})
	candidates = append(candidates, searchAccountPhones(ctx, localIP, account.OpenID, session.Identity.DeviceID)...)
	if len(uniquePrivate(candidates)) == 0 {
		candidates = append(candidates, scanAccountPhones(ctx, localIP)...)
	}
	candidates = uniquePrivate(candidates)
	if hint.IsValid() {
		candidates = uniquePrivate(append([]netip.Addr{hint}, candidates...))
	}
	var last error
	for _, address := range candidates {
		link, err := handshakeAccountPhone(ctx, address, account, session)
		if err == nil {
			if waitErr := waitPhoneSession(ctx, address); waitErr != nil {
				link.close()
				last = waitErr
				continue
			}
			return link, nil
		}
		last = err
		if hint.IsValid() && address == hint && (errors.Is(err, errLoginRequired) || errors.Is(err, errAccountPhoneRefused)) {
			return nil, err
		}
	}
	if last != nil && ctx.Err() == nil && !errors.Is(last, errLoginRequired) {
		return nil, last
	}
	return nil, errAccountPhoneMissing
}
