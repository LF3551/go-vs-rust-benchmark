FROM golang:1.27-trixie AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY main.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /api .

FROM debian:trixie-slim
COPY --from=build /api /api
USER nobody
EXPOSE 8080
ENTRYPOINT ["/api"]
