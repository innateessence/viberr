package main

import (
	"testing"

	"github.com/google/uuid"
)

func TestTicketID(t *testing.T) {
	id := ticketID("stockroom")
	if _, err := uuid.Parse(id); err != nil {
		t.Fatal(err)
	}
	if ticketID(" stockroom ") != id {
		t.Fatal("whitespace changed the ticket ID")
	}
	if ticketID("dispatch") == id {
		t.Fatal("different labels produced the same ticket ID")
	}
}
