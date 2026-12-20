package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"net"
	"net/netip"
	"strings"
	"testing"
	"time"

	"vivolinux/internal/vivo"
)

func TestWLANFrameRoundTripAndAcceptReply(t *testing.T) {
	request := wlanPayload{ID: pcsuitePayloadID, Type: 1, ServiceID: pcsuiteService, TargetID: "pc-id", DeviceName: "laptop", OpenID: "account", Bytes: []int{0}}
	frame, err := encodeWLAN(request)
	if err != nil || string(frame[:10]) != "PAY_LOAD_1" {
		t.Fatal("account connection frame was not encoded", err)
	}
	server, client := net.Pipe()
	defer server.Close()
	defer client.Close()
	go func() {
		server.Write(frame)
	}()
	got, err := readWLAN(client)
	if err != nil || got.TargetID != "pc-id" || len(got.Bytes) != 1 || got.Bytes[0] != 0 {
		t.Fatal("account connection frame was not decoded", got, err)
	}
}

func TestWLANHandshakeKeepsAcceptedSocketOpen(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	go func() {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		request, err := readWLAN(conn)
		if err != nil || request.OpenID != "same-account" || request.Bytes[0] != 0 || !strings.Contains(request.ExtraInfo, `"token":"session-token"`) {
			return
		}
		reply, _ := encodeWLAN(wlanPayload{ID: pcsuitePayloadID, Type: 1, ServiceID: pcsuiteService, TargetID: "phone", OpenID: "same-account", Bytes: []int{1}})
		conn.Write(reply)
		time.Sleep(200 * time.Millisecond)
	}()
	session := &vivo.Session{HostName: "laptop", Token: "session-token"}
	session.Identity.DeviceID = "pc-id"
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	host, port, err := net.SplitHostPort(listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	previous := wlanPort
	wlanPort = port
	defer func() { wlanPort = previous }()
	link, err := handshakeAccountPhone(ctx, netip.MustParseAddr(host), vivoAccount{OpenID: "same-account"}, session)
	if err != nil {
		t.Fatal("accepted account handshake failed", err)
	}
	link.close()
}

func TestSSDPReplyRequiresSameAccount(t *testing.T) {
	body, _ := json.Marshal(map[string]string{"openId": "same-account", "deviceId": "phone"})
	packet := []byte("RESPONSE * HTTP/1.1\r\nDATE:now\r\ncompatGsonStr:" + base64.StdEncoding.EncodeToString(body) + "\r\n\r\n")
	phone, ok := parseSSDPPhone(packet, netip.MustParseAddr("192.168.1.7"), "same-account")
	if !ok || phone.String() != "192.168.1.7" {
		t.Fatal("same-account SSDP reply was ignored")
	}
	if _, ok := parseSSDPPhone(packet, netip.MustParseAddr("192.168.1.7"), "other-account"); ok {
		t.Fatal("accepted another account's phone")
	}
}
