import streamlit as st

DASHBOARD_URL = (
    "https://metrologikabtang.github.io/Dashboard-Peneraan/"
)


def run():
    st.markdown(
        """
        <style>
            [data-testid="stHeader"],
            [data-testid="stSidebar"],
            [data-testid="stToolbar"],
            [data-testid="collapsedControl"],
            footer {
                display: none !important;
            }

            .block-container,
            [data-testid="stMainBlockContainer"] {
                max-width: 100% !important;
                width: 100% !important;
                padding: 0 !important;
                margin: 0 !important;
            }

            /* Dashboard tetap memenuhi area browser */
            iframe {
                position: fixed !important;
                inset: 0 !important;
                width: 100vw !important;
                height: 100vh !important;
                height: 100dvh !important;
                max-width: none !important;
                border: none !important;
                z-index: 999 !important;
            }

            /* Tombol Home mengambang di atas dashboard */
            div[data-testid="stButton"] {
                position: fixed !important;
                top: 12px !important;
                left: 50% !important;
                transform: translateX(-50%) !important;
                width: auto !important;
                z-index: 10000 !important;
            }
            div[data-testid="stButton"] button:hover {
                background: #164e63 !important;
                border-color: #22d3ee !important;
                color: white !important;
                transform: translateY(-1px);
            }
            div[data-testid="stButton"] button {
                min-height: 34px !important;
                padding: 5px 12px !important;
                border-radius: 8px !important;
                background: rgba(15, 23, 42, 0.88) !important;
                color: #e2e8f0 !important;
                border: 1px solid rgba(148, 163, 184, 0.35) !important;
                font-size: 12px !important;
                font-weight: 600 !important;
                box-shadow: none !important;
                backdrop-filter: blur(8px);
            }

            div[data-testid="stButton"] button:hover {
                background: #164e63 !important;
                border-color: #22d3ee !important;
                color: white !important;
            }
        </style>
        """,
        unsafe_allow_html=True
    )

    if st.button(
        "← SMART METRO",
        key="monitoring_nav_home"
    ):
        st.session_state.halaman = "home"
        st.rerun()

    if hasattr(st, "iframe"):
        st.iframe(DASHBOARD_URL, height=1000)
    else:
        import streamlit.components.v1 as components

        components.iframe(
            DASHBOARD_URL,
            height=1000,
            scrolling=True
        )