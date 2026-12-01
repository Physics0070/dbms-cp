SELECT DISTINCT
c.customer_id, c.name, c.email, c.city, c.country,
(SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id) AS total_orders,
(SELECT SUM(o.total) FROM orders o WHERE o.customer_id = c.customer_id) AS total_spending,
(SELECT COUNT(DISTINCT oi.product_id)
FROM orders o JOIN order_items oi ON o.order_id = oi.order_id
WHERE o.customer_id = c.customer_id) AS products_purchased,
(SELECT COUNT(DISTINCT p.category_id)
FROM orders o JOIN order_items oi ON o.order_id = oi.order_id
JOIN products p ON oi.product_id = p.product_id
WHERE o.customer_id = c.customer_id) AS categories_purchased
FROM customers c
LEFT JOIN orders o ON c.customer_id = o.customer_id
LEFT JOIN order_items oi ON o.order_id = oi.order_id
LEFT JOIN products p ON oi.product_id = p.product_id
WHERE c.customer_id IN (SELECT customer_id FROM orders WHERE total > 0)
ORDER BY (SELECT SUM(total) FROM orders WHERE customer_id = c.customer_id) DESC;
