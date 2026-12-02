"""
Evolutionary Optimizer using SciPy's mixed-integer differential_evolution package
"""

from scipy.optimize import differential_evolution, minimize # Bread and butter optimizer and minimizer for data
import numpy as np
import copy
import pickle
import csv
import os

from subfunctions_Phase4 import (
    define_batt_pack, define_chassis, define_edl_system,
      define_mission_events, define_motor, define_planet, define_rover, 
      get_cost_edl, get_cost_rover, F_rollingCorr , simulate_edl, simulate_rover, 
      end_of_mission_event, update_edl_state, redefine_edl_system)

from define_experiment import experiment1

# differential_evolution needs multiple parameters for this setup
# Define the function, bounds, arguments, integrality, constraints, seed etc...
# Start by gathering these values

MOTORS = ['base','base_he','torque','torque_he','speed','speed_he']
CHASSIS = ['steel','magnesium'] # DROP CARBON, STUPID EXPENSIVE
BATTERIES = ['LiFePO4','NiMH','NiCD','PbAcid-1','PbAcid-2','PbAcid-3']

BOUNDS = [
    (14.0, 19.0), # parachute diameter (m)
    (0.2, 0.7), # wheel radius (m)
    (250.0, 800.0), # chassis mass (kg)
    (0.05, 0.12), # gear diameter d2 (m)
    (100.0, 290.0), # fuel mass (kg)
    (0, len(CHASSIS) - 1), # Chasis materials
    (0, len(MOTORS) - 1), # Motor types
    (0, len(BATTERIES) - 1), # Battery types
    (1,45), # number of battery packs
]

INTEGRALITY = [0,0,0,0,0,1,1,1,1] # 1 for discrete, 0 for continuous

INITAL_CONDITIONS = [

]

HARD_CONSTRAINTS = [
    40_000, # Min Chassis strength (mpa)
    7.2e6,  # Max Cost ($)
    1,      # Max touchdown speed (m/s)
    1000,   # Distance traveled
]

 # define random terrain
def make_terrain(n_random = 5, seed=42):
    """Returns modified environments for training. 
    Random angle spikes at random locations along environment"""
    rng = np.random.default_rng(seed)
    base_exp, end_event = experiment1()
    exp_final = [copy.deepcopy(base_exp)]

    n_pts = len(base_exp['alpha_dist'])

    for _ in range(n_random):
        exp = copy.deepcopy(base_exp) # Copy the exp dict
        angles = rng.normal(loc=5.5, scale=5.5, size=n_pts) # choose random angels
        spikes = rng.choice(n_pts, size=rng.integers(1,3), replace=False) # choose random angle locations
        angles[spikes] += rng.uniform(4.0, 10.0, size=len(spikes))
        exp['alpha_deg'] = np.clip(angles, -10.0, 24.0)
        exp_final.append(exp)
    return exp_final, end_event # returns modified environment, random angle spikes at random locations


# Build edl dict with chosen bounds
# x = [chute_d, wheel_r, chassis_m, d2, fuel_m, chassis_i, motor_i, batt_i, batt_n]
def build_edl(x):
    """Build EDL with selected values"""
    edl = define_edl_system()                                           # Baseline
    edl['parachute']['diameter'] = x[0]                                 # chute_d
    edl['rover']['wheel_assembly']['wheel']['radius'] = x[1]            # wheel_r
    edl['rover']['chassis']['mass'] = x[2]                              # chassis_m
    edl['rover']['wheel_assembly']['speed_reducer']['diam_gear'] = x[3] # d2
    edl["rocket"]["initial_fuel_mass"] = x[4]                           # fuel_m (inital mass)
    edl["rocket"]["fuel_mass"] = x[4]                                   # fuel_m
    edl = define_chassis(edl, CHASSIS[int(round(x[5]))])                # chassis_i
    edl = define_motor(edl, MOTORS[int(round(x[6]))])                   # motor_i
    edl = define_batt_pack(edl, BATTERIES[int(round(x[7]))], int(round(x[8]))) # batt_i, batt_n

    return redefine_edl_system(edl)


# BEFORE READING THIS FUNCTION
# UNDERSTAND, ITS TRYING TO MINIMIZE, SO HIGH SCORE IS BAD AND A LOW SCORE IS GOOD
def objective(x, terrain, end_event):
    edl = build_edl(x)

    # Check constraints, capacity, speed, etc...
    strength = edl['rover']['chassis']['strength']
    cost = get_cost_edl(edl)
    # Check required stat values for early return
    if strength < HARD_CONSTRAINTS[0] or cost > HARD_CONSTRAINTS[1]:
        # Return poor score 
        # Too little strength? return value based on amount under
        # same with cost but reverse
        return 1e5 + max(0, HARD_CONSTRAINTS[0] - strength) + max(0, (cost - HARD_CONSTRAINTS[1])/ 100.0) 

    # EDL simulation
    planet = define_planet()
    events = define_mission_events()
    try:
        t_edl_arr, _, edl_post = simulate_edl(edl,planet,events, 5000, False)
    except:
        # if there is an error with simualtion, return poor score
        return 5e5

    # Rover touchdown failure
    td_speed = edl_post.get('rover_touchdown_speed', 999.0)
    if (
        not edl_post['rover']['on_ground'] # if its not on the ground
        or abs(td_speed) > HARD_CONSTRAINTS[2] # is too fast on touchdown
        or abs(edl_post['velocity']) > HARD_CONSTRAINTS[2] # is too fast after touchdown
        or edl_post['altitude'] < edl_post['sky_crane']['danger_altitude'] # triggered sky crane too late
    ): 
        return 5e4 + 5e3 * abs(td_speed) # score based on touchdown speed

    # Terrain simulation
    # battery max charge
    max_e_per_m = (edl_post['rover']['power_subsys']['battery']['capacity'] * 0.95) / end_event['max_distance']
    times = []
    penalty = 0.0

    for exp in terrain:
        try:
            rov = simulate_rover(copy.deepcopy(edl_post['rover']), planet, exp, end_event)
        except Exception:
            return 5e4 # if error return poor score
        
        # check rover output data
        tel = rov['telemetry'] # rov telemetry
        # check is distance traveled is under max distance (min maxing)
        # if the rover goes over max distance, it is TOO MUCH, can use less
        if tel['distance_traveled'] < end_event['max_distance'] - 1.0:
            # flat value times the distance over
            penalty += 2e4 * (1.0 + (end_event["max_distance"] - tel["distance_traveled"]) / 1000.0)
        if tel['energy_per_distance'] > max_e_per_m:
            penalty += 1e4 * (1.0 + (tel["energy_per_distance"] - max_e_per_m) / max_e_per_m)
        # append completion time of rover
        times.append(tel['completion_time'])

    # if there is a penalty, punish harder
    if penalty > 0:
        return float(t_edl_arr[-1] + np.mean(times) + penalty)

    # return normally without penalty
    return float(t_edl_arr[-1] + 0.75 * np.mean(times) + 0.25 * np.max(times))

# === NEW OPTIMIZER AND CSV CONVERTER ===

# Run optimizer for chosen canidate, lock the discrete variables in and only change continuous
def polish_candidate(x_best, terrains, end_event):
    """Locks the 4 discrete variables and polishes the 5 continuous variables."""
    lows = np.array([b[0] for b in BOUNDS[:5]], dtype=float) # low values
    highs = np.array([b[1] for b in BOUNDS[:5]], dtype=float) # high values
    x_disc = np.round(x_best[5:]) # best values (current)

    # Will utilize COBYLA minimize optimizer (scipy.optimizer.minimize)
    # (As recommended from prof in PDF)
    # Should be good to find min values for rover

    # Normalize continuous vars to [0, 1] so COBYLA steps evenly across all the different scales
    # learned the hard way...
    u0 = (np.array(x_best[:5]) - lows) / (highs - lows)

    # wrap the objective func to work with minimize
    # objective expects real values (m, kg, etc...)
    # minimize wants everything scaled, 0 to 1
    def wrapped_obj(u):
        # clips the u values, for minimize
        # so it dosent go out of range
        u_clipped = np.clip(u, 0.0, 1.0)

        # Get the x ranges for objective() in normal units
        x_cont = lows + u_clipped * (highs - lows)
        x_full = np.concatenate([x_cont, x_disc])        
        return objective(x_full, terrains, end_event)

    res_polish = minimize(
        wrapped_obj,                                # Wrapped function
        u0,                                         # Array of scale values
        method="COBYLA",                            # COBYLA method
        bounds=[(0.0, 1.0)] * 5,                    # 0 to 1 bounds, 5 values
        options={"maxiter": 200,                    # number of steps
                 "rhobeg": 0.05},                   # step size of 5% in scale
    )

    # undo scaling on values
    # return normally scaled values as output
    x_polished = np.concatenate([lows + np.clip(res_polish.x, 0.0, 1.0) * (highs - lows), x_disc])
    return x_polished, float(res_polish.fun)

# Now CSV function
# To compare values in excel, pick with human intuition through multiple trials
# run a Monte carlo 100 trials
# stress test the polished rover

def stress_test_and_log(x, seed_e, stress_terrains, end_event, csv_path="rover_results.csv"):
    """Runs EDL once, tests the rover on all stress terrains, and appends metrics to CSV."""
    # Gather variables 
    edl = build_edl(x)
    planet = define_planet()
    events = define_mission_events()
    cost = get_cost_edl(edl)

    # Simulate edl
    t_edl_arr, _, edl_post = simulate_edl(edl, planet, events, 5000, False)

    # Collect all the infromation
    edl_time = float(t_edl_arr[-1])
    td_speed = edl_post.get("rover_touchdown_speed", 999.0)

    batt_cap = edl_post["rover"]["power_subsys"]["battery"]["capacity"]
    max_dist = end_event["max_distance"]

    rover_times = []
    stalls = 0
    max_batt_pct = 0.0

    # Load in all the different terrains
    for exp in stress_terrains:
        # Simulate the rover for every terrain
        rov = simulate_rover(copy.deepcopy(edl_post["rover"]), planet, exp, end_event)
        tel = rov["telemetry"]

        # Battery data
        batt_pct = (tel["energy_per_distance"] * max_dist) / batt_cap * 100.0
        max_batt_pct = max(max_batt_pct, batt_pct)
        # Check if the rover stalls 
        if tel["distance_traveled"] < max_dist - 1.0:
            stalls += 1
        else:
            rover_times.append(tel["completion_time"])
        
    n_tracks = len(stress_terrains)
    total_times = [edl_time + t for t in rover_times]
    # All the CSV rows
    row = {
        "seed": seed_e,
        "chassis": CHASSIS[int(round(x[5]))],
        "motor": MOTORS[int(round(x[6]))],
        "battery": BATTERIES[int(round(x[7]))],
        "batt_modules": int(round(x[8])),
        "chute_d": round(x[0], 4),
        "wheel_r": round(x[1], 4),
        "chassis_m": round(x[2], 2),
        "d2": round(x[3], 5),
        "fuel_m": round(x[4], 2),
        "cost": round(cost, 2),
        "td_speed": round(td_speed, 4),
        "edl_time": round(edl_time, 2),
        "mean_total_time": round(float(np.mean(total_times)), 2) if total_times else -1,
        "p95_total_time": round(float(np.percentile(total_times, 95)), 2) if total_times else -1,
        "stall_rate_pct": round(100.0 * stalls / n_tracks, 1),
        "max_batt_pct": round(max_batt_pct, 2),
    }
    # Create CSV
    file_exists = os.path.isfile(csv_path)
    with open(csv_path, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=row.keys())
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)

    return row
# Run the functions!
if __name__ == '__main__':

    train_terrains, end_event = make_terrain(n_random=6, seed=42)
    stress_terrains, _ = make_terrain(n_random=100, seed=898)

    # Create evolution rovers, to minimize
    # Generate the seeds, instead of doing them manually

    seeds = np.random.default_rng().choice(100_000, size=25,replace=False).tolist()

    for seed_e in seeds: # Evolution Seeds 
        # time to apply all the values
        print(f"\n--- Running Evolution Seed {seed_e} ---")
        res = differential_evolution(
            func= objective,            # main function
            bounds=BOUNDS,              # bounds of function
            integrality=INTEGRALITY,    # what values are continious/discrete
            args=(train_terrains, end_event), # arguments for function
            popsize=25,                 # total population = popsize * len(BOUNDS)
            maxiter=200,                 # maximum number of generations over which the entire population is evolved
            tol=0.002,                  # tolerance to stop, makes it smaller for more change for smaller values (good for chassis_m and chute_d)
            workers=-1,                 # CPU cores
            updating='deferred',        # needed for workers = -1
            polish = False,             # polish final choice
            disp = True,                # prints out function every iteration
            seed = seed_e,                 # Seed, changes random values
        )

        # Polish current rovers continuous variables (keep whichever scores better)
        x_pol, f_pol = polish_candidate(res.x, train_terrains, end_event)
        x_winner = x_pol if f_pol < res.fun else res.x

        # Stress test on 100 terrains and append to CSV
        metrics = stress_test_and_log(x_winner, seed_e, stress_terrains, end_event)
        print(f"Seed {seed_e} Summary: {metrics}")

        # Save each pickle
        best_edl = build_edl(x_winner)
        best_edl["team_name"] = "Darwins Speedster"
        best_edl["team_number"] = 11
        with open(f"rovers/candidate_seed_{seed_e}.pickle", "wb") as f:
            pickle.dump(best_edl, f, protocol=pickle.HIGHEST_PROTOCOL)