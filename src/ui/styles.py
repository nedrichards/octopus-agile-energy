def get_css():
    """Keep Adwaita's widget colours, card surfaces and focus styles."""
    return """
    .price-title {
        font-size: 2.8rem;
        font-weight: 700;
    }

    .price-negative .heading { color: var(--accent-color); }
    .price-low .heading { color: var(--success-color); }
    .price-medium .heading { color: var(--warning-color); }
    .price-high .heading { color: var(--error-color); }

    .paid-rate-chart, .usage-metric-card {
        padding: 14px;
    }

    .usage-metric-value {
        font-size: 1.35rem;
        font-weight: 700;
        font-feature-settings: "tnum";
    }
    """
