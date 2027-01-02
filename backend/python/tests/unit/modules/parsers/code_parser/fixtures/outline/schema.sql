-- Shop schema.
CREATE TABLE customers (
  id INT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  created_at TIMESTAMP DEFAULT now()
);

CREATE TABLE products (
  id INT PRIMARY KEY,
  title TEXT NOT NULL,
  price_cents INT NOT NULL
);

CREATE TABLE orders (
  id INT PRIMARY KEY,
  customer_id INT REFERENCES customers(id),
  placed_at TIMESTAMP
);

CREATE TABLE order_items (
  order_id INT REFERENCES orders(id),
  product_id INT REFERENCES products(id),
  quantity INT NOT NULL
);

CREATE INDEX orders_by_customer ON orders (customer_id);

-- Orders of the last week.
CREATE VIEW recent_orders AS SELECT * FROM orders WHERE placed_at > now() - INTERVAL '7 days';

CREATE MATERIALIZED VIEW product_sales AS
  SELECT product_id, sum(quantity) AS sold FROM order_items GROUP BY product_id;

CREATE FUNCTION order_total(o INT) RETURNS INT AS $$
  SELECT sum(p.price_cents * i.quantity) FROM order_items i JOIN products p ON p.id = i.product_id WHERE i.order_id = o
$$ LANGUAGE sql;

CREATE FUNCTION customer_count() RETURNS INT AS $$ SELECT count(*) FROM customers $$ LANGUAGE sql;

INSERT INTO products VALUES (1, 'pen', 120);
