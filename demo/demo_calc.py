def calculate_total(subtotal, tax_rate=0.18, discount=0):
    return (subtotal - discount) * (1 + tax_rate)
