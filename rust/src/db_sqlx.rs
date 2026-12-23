use sqlx::{Row, postgres::{PgPool, PgPoolOptions, PgRow}};

use crate::{DbResult, INSERT_ORDER, NewOrder, Order, SELECT_ORDER, SELECT_ORDERS};

pub const NAME: &str = "sqlx";

pub struct Db(PgPool);

fn order(row: &PgRow) -> Order {
    Order {
        id: row.get(0),
        customer_id: row.get(1),
        status: row.get(2),
        items: row.get(3),
        total_cents: row.get(4),
        created_at: row.get(5),
    }
}

impl Db {
    pub async fn connect(url: &str) -> DbResult<Self> {
        // By default sqlx checks a pooled connection with a round trip to the server before
        // every checkout. SQLX_PING=off turns that off, which is what pgx and deadpool do.
        let ping = std::env::var("SQLX_PING").map_or(true, |v| v != "off");
        let pool = PgPoolOptions::new()
            .max_connections(16)
            .min_connections(16)
            .test_before_acquire(ping)
            .connect(url)
            .await?;
        Ok(Self(pool))
    }

    pub async fn get_order(&self, id: i64) -> DbResult<Option<Order>> {
        let row = sqlx::query(SELECT_ORDER).bind(id).fetch_optional(&self.0).await?;
        Ok(row.as_ref().map(order))
    }

    pub async fn list_orders(&self, customer_id: i64) -> DbResult<Vec<Order>> {
        let rows = sqlx::query(SELECT_ORDERS).bind(customer_id).fetch_all(&self.0).await?;
        Ok(rows.iter().map(order).collect())
    }

    pub async fn create_order(&self, new: &NewOrder) -> DbResult<Order> {
        let row = sqlx::query(INSERT_ORDER)
            .bind(new.customer_id)
            .bind(new.items)
            .bind(new.total_cents)
            .fetch_one(&self.0)
            .await?;
        Ok(order(&row))
    }
}
