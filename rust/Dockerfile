FROM rust:1.100-slim-trixie AS build
ARG DRIVER=driver-tokio-postgres
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
RUN mkdir src && echo 'fn main() {}' > src/main.rs && cargo fetch --locked
COPY src src
RUN cargo build --release --locked --no-default-features --features "$DRIVER" && cp target/release/api /api

FROM debian:trixie-slim
COPY --from=build /api /api
USER nobody
EXPOSE 8080
ENTRYPOINT ["/api"]
