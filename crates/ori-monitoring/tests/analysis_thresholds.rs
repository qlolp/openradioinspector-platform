mod analysis_support;

#[test]
fn thresholds_analyses_match_python_oracle() {
    analysis_support::check_group("thresholds");
}
