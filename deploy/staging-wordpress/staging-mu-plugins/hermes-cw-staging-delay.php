<?php
/**
 * Plugin Name: Hermes CW staging delay (STAGING ONLY)
 * Description: Test hook for scripts/staging_wp_conditional_check.py. Never install on a real site.
 *
 * Mounted only by deploy/staging-wordpress/docker-compose.yml. When a logged-in caller sends
 * "X-Hermes-Staging-Delay-Ms: <n>" (capped at 5000) to a WordPress whose environment type is
 * "local", the REST request sleeps after rest_pre_dispatch and before the endpoint callback.
 * That holds a conditional write between hermes-conditional-writes' first check and its
 * last-moment re-check, so the check script can land an unconditional write in that window and
 * prove the re-check refuses the stale write.
 */

defined( 'ABSPATH' ) || exit;

if ( 'local' === wp_get_environment_type() ) {
	add_filter(
		'rest_request_before_callbacks',
		static function ( $response, $handler, $request ) {
			$ms = $request->get_header( 'x_hermes_staging_delay_ms' );
			if ( null !== $ms && ctype_digit( $ms ) && is_user_logged_in() ) {
				usleep( min( (int) $ms, 5000 ) * 1000 );
			}
			return $response;
		},
		10,
		3
	);
}
