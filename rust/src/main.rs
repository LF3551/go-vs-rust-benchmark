//! Order API used by the benchmark: axum + tokio. Mirrors go/main.go.
//! The Postgres driver is picked at build time: `driver-sqlx` or `driver-tokio-postgres`.
use std::{collections::HashMap, sync::Arc};

use axum::{
    Json, Router,
    extract::{Path, State},
    http::StatusCode,
    routing::{get, post},
};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

#[cfg(feature = "driver-sqlx")]
#[path = "db_sqlx.rs"]
mod db;
#[cfg(all(feature = "driver-tokio-postgres", not(feature = "driver-sqlx")))]
#[path = "db_tokio_postgres.rs"]
mod db;

pub type DbResult<T> = Result<T, Box<dyn std::error::Error + Send + Sync>>;

pub const SELECT_ORDER: &str =
    "SELECT id, customer_id, status, items, total_cents, created_at FROM orders WHERE id = $1";
pub const SELECT_ORDERS: &str = "SELECT id, customer_id, status, items, total_cents, created_at \
     FROM orders WHERE customer_id = $1 ORDER BY created_at DESC LIMIT 50";
pub const INSERT_ORDER: &str = "INSERT INTO orders (customer_id, status, items, total_cents) \
     VALUES ($1, 'new', $2, $3) RETURNING id, customer_id, status, items, total_cents, created_at";

#[derive(Serialize)]
pub struct Order {
    pub id: i64,
    pub customer_id: i64,
    pub status: String,
    pub items: i32,
    pub total_cents: i64,
    pub created_at: DateTime<Utc>,
}

#[derive(Deserialize)]
pub struct NewOrder {
    pub customer_id: i64,
    pub items: i32,
    pub total_cents: i64,
}

#[derive(Deserialize)]
#[allow(dead_code)]
struct Event {
    id: i64,
    customer_id: i64,
    category: String,
    amount_cents: i64,
    ts: String,
    tags: Vec<String>,
}

#[derive(Deserialize)]
struct AnalyzeRequest {
    events: Vec<Event>,
}

#[derive(Serialize)]
struct CategoryTotal<'a> {
    category: &'a str,
    count: i64,
    total_cents: i64,
}

#[derive(Serialize)]
struct CustomerTotal {
    customer_id: i64,
    orders: i64,
    total_cents: i64,
}

#[derive(Serialize)]
struct AnalyzeResponse<'a> {
    count: usize,
    total_cents: i64,
    p95_amount_cents: i64,
    by_category: Vec<CategoryTotal<'a>>,
    top_customers: Vec<CustomerTotal>,
}

type App = State<Arc<db::Db>>;

fn db_error<E>(_: E) -> StatusCode {
    StatusCode::INTERNAL_SERVER_ERROR
}

async fn get_order(State(db): App, Path(id): Path<i64>) -> Result<Json<Order>, StatusCode> {
    match db.get_order(id).await.map_err(db_error)? {
        Some(order) => Ok(Json(order)),
        None => Err(StatusCode::NOT_FOUND),
    }
}

async fn list_orders(State(db): App, Path(id): Path<i64>) -> Result<Json<Vec<Order>>, StatusCode> {
    db.list_orders(id).await.map(Json).map_err(db_error)
}

async fn create_order(
    State(db): App,
    Json(new): Json<NewOrder>,
) -> Result<(StatusCode, Json<Order>), StatusCode> {
    let order = db.create_order(&new).await.map_err(db_error)?;
    Ok((StatusCode::CREATED, Json(order)))
}

/// The CPU-bound endpoint: no database, only JSON decoding, grouping and sorting.
async fn analyze(Json(req): Json<AnalyzeRequest>) -> axum::response::Response {
    use axum::response::IntoResponse;

    let mut total_cents = 0;
    let mut amounts = Vec::with_capacity(req.events.len());
    let mut categories: HashMap<&str, (i64, i64)> = HashMap::new();
    let mut customers: HashMap<i64, (i64, i64)> = HashMap::new();
    for e in &req.events {
        total_cents += e.amount_cents;
        amounts.push(e.amount_cents);
        let c = categories.entry(e.category.as_str()).or_default();
        c.0 += 1;
        c.1 += e.amount_cents;
        let u = customers.entry(e.customer_id).or_default();
        u.0 += 1;
        u.1 += e.amount_cents;
    }
    let mut p95_amount_cents = 0;
    if !amounts.is_empty() {
        amounts.sort_unstable();
        p95_amount_cents = amounts[(amounts.len() * 95 + 99) / 100 - 1];
    }
    let mut by_category: Vec<_> = categories
        .into_iter()
        .map(|(category, (count, total_cents))| CategoryTotal { category, count, total_cents })
        .collect();
    by_category.sort_unstable_by(|a, b| {
        b.total_cents.cmp(&a.total_cents).then(a.category.cmp(b.category))
    });
    let mut top_customers: Vec<_> = customers
        .into_iter()
        .map(|(customer_id, (orders, total_cents))| CustomerTotal { customer_id, orders, total_cents })
        .collect();
    top_customers.sort_unstable_by(|a, b| {
        b.total_cents.cmp(&a.total_cents).then(a.customer_id.cmp(&b.customer_id))
    });
    top_customers.truncate(10);

    Json(AnalyzeResponse {
        count: req.events.len(),
        total_cents,
        p95_amount_cents,
        by_category,
        top_customers,
    })
    .into_response()
}

#[tokio::main]
async fn main() {
    let url = std::env::var("DATABASE_URL").expect("DATABASE_URL");
    let db = db::Db::connect(&url).await.expect("database");
    let app = Router::new()
        .route("/health", get(|| async { "ok" }))
        .route("/orders/{id}", get(get_order))
        .route("/customers/{id}/orders", get(list_orders))
        .route("/orders", post(create_order))
        .route("/analyze", post(analyze))
        .with_state(Arc::new(db));
    let threads = std::thread::available_parallelism().map_or(0, |n| n.get());
    eprintln!("listening on :8080, threads={threads}, driver={}", db::NAME);
    let listener = tokio::net::TcpListener::bind("0.0.0.0:8080").await.expect("bind");
    axum::serve(listener, app).await.expect("serve");
}
