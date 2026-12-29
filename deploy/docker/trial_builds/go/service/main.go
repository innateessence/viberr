package main

import (
	"fmt"
	"strings"

	"github.com/google/uuid"
)

func ticketID(label string) string {
	return uuid.NewSHA1(uuid.NameSpaceURL, []byte(strings.TrimSpace(label))).String()
}

func main() {
	fmt.Println(ticketID("stockroom"))
}
