use deadpool_postgres::{Config, Pool, PoolConfig, Runtime};
use tokio_postgres::{NoTls, Row};

use crate::{DbResult, INSERT_ORDER, NewOrder, Order, SELECT_ORDER, SELECT_ORDERS};

pub const NAME: &str = "tokio-postgres";

pub struct Db(Pool);

fn order(row: &Row) -> Order {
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
        let mut cfg = Config::new();
        cfg.url = Some(url.to_owned());
        cfg.pool = Some(PoolConfig::new(16));
        let pool = cfg.create_pool(Some(Runtime::Tokio1), NoTls)?;
        // Open every connection up front, like the other two services do.
        let mut warm = Vec::new();
        for _ in 0..16 {
            warm.push(pool.get().await?);
        }
        Ok(Self(pool))
    }

    pub async fn get_order(&self, id: i64) -> DbResult<Option<Order>> {
        let client = self.0.get().await?;
        let stmt = client.prepare_cached(SELECT_ORDER).await?;
        Ok(client.query_opt(&stmt, &[&id]).await?.as_ref().map(order))
    }

    pub async fn list_orders(&self, customer_id: i64) -> DbResult<Vec<Order>> {
        let client = self.0.get().await?;
        let stmt = client.prepare_cached(SELECT_ORDERS).await?;
        Ok(client.query(&stmt, &[&customer_id]).await?.iter().map(order).collect())
    }

    pub async fn create_order(&self, new: &NewOrder) -> DbResult<Order> {
        let client = self.0.get().await?;
        let stmt = client.prepare_cached(INSERT_ORDER).await?;
        let row = client.query_one(&stmt, &[&new.customer_id, &new.items, &new.total_cents]).await?;
        Ok(order(&row))
    }
}
