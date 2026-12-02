import pickle

file = 'The Prodigal Son/FA26_Sec501_Team11.pickle'
with open(file,'rb') as f:
    print(pickle.load(f))