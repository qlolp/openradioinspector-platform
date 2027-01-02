mod analysis_support;

#[test]
fn observation_analyses_match_python_oracle() {
    analysis_support::check_group("observation");
}
