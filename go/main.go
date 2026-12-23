// Order API used by the benchmark: net/http + pgx. Mirrors rust/src/main.rs.
package main

import (
	"cmp"
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"io"
	"log"
	"net/http"
	"os"
	"runtime"
	"slices"
	"strconv"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

type Order struct {
	ID         int64     `json:"id"`
	CustomerID int64     `json:"customer_id"`
	Status     string    `json:"status"`
	Items      int32     `json:"items"`
	TotalCents int64     `json:"total_cents"`
	CreatedAt  time.Time `json:"created_at"`
}

type NewOrder struct {
	CustomerID int64 `json:"customer_id"`
	Items      int32 `json:"items"`
	TotalCents int64 `json:"total_cents"`
}

type Event struct {
	ID          int64    `json:"id"`
	CustomerID  int64    `json:"customer_id"`
	Category    string   `json:"category"`
	AmountCents int64    `json:"amount_cents"`
	TS          string   `json:"ts"`
	Tags        []string `json:"tags"`
}

type AnalyzeRequest struct {
	Events []Event `json:"events"`
}

type CategoryTotal struct {
	Category   string `json:"category"`
	Count      int64  `json:"count"`
	TotalCents int64  `json:"total_cents"`
}

type CustomerTotal struct {
	CustomerID int64 `json:"customer_id"`
	Orders     int64 `json:"orders"`
	TotalCents int64 `json:"total_cents"`
}

type AnalyzeResponse struct {
	Count          int             `json:"count"`
	TotalCents     int64           `json:"total_cents"`
	P95AmountCents int64           `json:"p95_amount_cents"`
	ByCategory     []CategoryTotal `json:"by_category"`
	TopCustomers   []CustomerTotal `json:"top_customers"`
}

const orderColumns = "id, customer_id, status, items, total_cents, created_at"

var (
	pool      *pgxpool.Pool
	useJSONv2 = os.Getenv("JSON") == "v2"
)

func writeJSON(w http.ResponseWriter, status int, v any) {
	var (
		body []byte
		err  error
	)
	if useJSONv2 {
		body, err = jsonv2.Marshal(v)
	} else {
		body, err = json.Marshal(v)
	}
	if err != nil {
		http.Error(w, "encode", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	w.Write(body)
}

func readJSON(r *http.Request, v any) error {
	body, err := io.ReadAll(http.MaxBytesReader(nil, r.Body, 2<<20))
	if err != nil {
		return err
	}
	if useJSONv2 {
		return jsonv2.Unmarshal(body, v)
	}
	return json.Unmarshal(body, v)
}

func scanOrder(row pgx.Row) (Order, error) {
	var o Order
	err := row.Scan(&o.ID, &o.CustomerID, &o.Status, &o.Items, &o.TotalCents, &o.CreatedAt)
	o.CreatedAt = o.CreatedAt.UTC()
	return o, err
}

func getOrder(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
	if err != nil {
		http.Error(w, "bad id", http.StatusBadRequest)
		return
	}
	o, err := scanOrder(pool.QueryRow(r.Context(), "SELECT "+orderColumns+" FROM orders WHERE id = $1", id))
	if errors.Is(err, pgx.ErrNoRows) {
		http.Error(w, "not found", http.StatusNotFound)
		return
	}
	if err != nil {
		http.Error(w, "db", http.StatusInternalServerError)
		return
	}
	writeJSON(w, http.StatusOK, o)
}

func listOrders(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
	if err != nil {
		http.Error(w, "bad id", http.StatusBadRequest)
		return
	}
	rows, err := pool.Query(r.Context(),
		"SELECT "+orderColumns+" FROM orders WHERE customer_id = $1 ORDER BY created_at DESC LIMIT 50", id)
	if err != nil {
		http.Error(w, "db", http.StatusInternalServerError)
		return
	}
	defer rows.Close()
	orders := make([]Order, 0, 50)
	for rows.Next() {
		o, err := scanOrder(rows)
		if err != nil {
			http.Error(w, "db", http.StatusInternalServerError)
			return
		}
		orders = append(orders, o)
	}
	if rows.Err() != nil {
		http.Error(w, "db", http.StatusInternalServerError)
		return
	}
	writeJSON(w, http.StatusOK, orders)
}

func createOrder(w http.ResponseWriter, r *http.Request) {
	var in NewOrder
	if err := readJSON(r, &in); err != nil {
		http.Error(w, "bad body", http.StatusBadRequest)
		return
	}
	o, err := scanOrder(pool.QueryRow(r.Context(),
		"INSERT INTO orders (customer_id, status, items, total_cents) VALUES ($1, 'new', $2, $3) RETURNING "+orderColumns,
		in.CustomerID, in.Items, in.TotalCents))
	if err != nil {
		http.Error(w, "db", http.StatusInternalServerError)
		return
	}
	writeJSON(w, http.StatusCreated, o)
}

// analyze is the CPU-bound endpoint: no database, only JSON decoding, grouping and sorting.
func analyze(w http.ResponseWriter, r *http.Request) {
	var in AnalyzeRequest
	if err := readJSON(r, &in); err != nil {
		http.Error(w, "bad body", http.StatusBadRequest)
		return
	}
	out := AnalyzeResponse{Count: len(in.Events), ByCategory: []CategoryTotal{}, TopCustomers: []CustomerTotal{}}
	categories := map[string]*CategoryTotal{}
	customers := map[int64]*CustomerTotal{}
	amounts := make([]int64, 0, len(in.Events))
	for i := range in.Events {
		e := &in.Events[i]
		out.TotalCents += e.AmountCents
		amounts = append(amounts, e.AmountCents)
		c, ok := categories[e.Category]
		if !ok {
			c = &CategoryTotal{Category: e.Category}
			categories[e.Category] = c
		}
		c.Count++
		c.TotalCents += e.AmountCents
		u, ok := customers[e.CustomerID]
		if !ok {
			u = &CustomerTotal{CustomerID: e.CustomerID}
			customers[e.CustomerID] = u
		}
		u.Orders++
		u.TotalCents += e.AmountCents
	}
	if len(amounts) > 0 {
		slices.Sort(amounts)
		out.P95AmountCents = amounts[(len(amounts)*95+99)/100-1]
	}
	for _, c := range categories {
		out.ByCategory = append(out.ByCategory, *c)
	}
	slices.SortFunc(out.ByCategory, func(a, b CategoryTotal) int {
		return cmp.Or(cmp.Compare(b.TotalCents, a.TotalCents), cmp.Compare(a.Category, b.Category))
	})
	for _, u := range customers {
		out.TopCustomers = append(out.TopCustomers, *u)
	}
	slices.SortFunc(out.TopCustomers, func(a, b CustomerTotal) int {
		return cmp.Or(cmp.Compare(b.TotalCents, a.TotalCents), cmp.Compare(a.CustomerID, b.CustomerID))
	})
	if len(out.TopCustomers) > 10 {
		out.TopCustomers = out.TopCustomers[:10]
	}
	writeJSON(w, http.StatusOK, out)
}

func main() {
	cfg, err := pgxpool.ParseConfig(os.Getenv("DATABASE_URL"))
	if err != nil {
		log.Fatal(err)
	}
	cfg.MaxConns, cfg.MinConns = 16, 16
	pool, err = pgxpool.NewWithConfig(context.Background(), cfg)
	if err != nil {
		log.Fatal(err)
	}
	if err := pool.Ping(context.Background()); err != nil {
		log.Fatal(err)
	}

	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) { w.Write([]byte("ok")) })
	mux.HandleFunc("GET /orders/{id}", getOrder)
	mux.HandleFunc("GET /customers/{id}/orders", listOrders)
	mux.HandleFunc("POST /orders", createOrder)
	mux.HandleFunc("POST /analyze", analyze)

	log.Printf("listening on :8080, threads=%d, json=%s", runtime.GOMAXPROCS(0), map[bool]string{true: "v2", false: "v1"}[useJSONv2])
	srv := &http.Server{Addr: ":8080", Handler: mux, ReadHeaderTimeout: 5 * time.Second}
	log.Fatal(srv.ListenAndServe())
}
